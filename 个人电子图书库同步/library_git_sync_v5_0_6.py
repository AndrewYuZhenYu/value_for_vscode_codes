# -*- coding: utf-8 -*-
"""Cross-platform additive GitHub library sync. Python 3.9+, Git; no pip packages."""
from __future__ import annotations
import codecs
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import queue
import signal
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from http.client import HTTPException
from contextlib import contextmanager
import unicodedata
from dataclasses import dataclass
from urllib.parse import quote
from urllib.request import urlopen, Request
from urllib.error import HTTPError, URLError

MIB = 1024 ** 2
LIMIT = 100 * MIB
BATCH = 400 * MIB
WORKERS = 4
HTTP_TIMEOUT = 20
HTTP_DEADLINE = 600
GIT_IDLE = 90
GIT_DEADLINE = 1800
DEFAULT_REMOTE = 'https://github.com/AndrewYuZhenYu/DigitalLibraryFiles.git'
FORMATS = set('.pdf .epub .mobi .azw3 .azw .djvu .fb2 .txt .doc .docx .ppt .pptx .chm .rtf .cbz .cbr'.split())
SENSITIVE = ('成绩单', '身份证', '护照', '银行卡', '密码', '体检报告', '个人简历', '户口簿', 'transcript', 'passport', 'password')
FIELDS = ['sha256', 'filename', 'provider', 'url', 'password', 'path', 'linkType']
HOME = Path.home() / '.library_git_sync'
TRANSIENT = re.compile(r'schannel|SSL/TLS|handshake|timed? out|timeout|connection (?:reset|closed|failed|refused)|failed to connect|could not resolve|HTTP (?:429|5\d\d)|RPC failed|remote end hung up|early EOF|broken pipe|unexpected disconnect|network is unreachable|operation too slow', re.I)
PERMANENT = re.compile(r'non-fast-forward|fetch first|rejected|authentication failed|permission denied|repository not found|HTTP (?:401|403|404)|certificate problem|certificate verify failed|pre-receive hook declined|exceeds.*limit', re.I)

class GitError(RuntimeError):
    pass

def out(s=''):
    print(s, flush=True)

def text(b):
    return b.decode('utf-8', errors='replace').strip()

def prompt(label, default=''):
    raw = input(f'{label}' + (f' [{default}]' if default else '') + ': ').strip()
    return raw or str(default)

def confirm(label, default=True):
    return yes_no(label, default)

def path_input(s):
    return Path(os.path.expandvars(s.strip().strip('"').strip("'"))).expanduser().resolve()

def load_json(p, default):
    try:
        return json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default

def atomic_json(p, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.sync-', suffix='.tmp', dir=p.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(name, p)
    finally:
        Path(name).unlink(missing_ok=True)

def write_csv(p, fields, rows):
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.sync-', suffix='.tmp', dir=p.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8-sig', newline='') as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)
        os.replace(name, p)
    finally:
        Path(name).unlink(missing_ok=True)

def remove_stale_report(path):
    """Remove an obsolete, fixed-name auxiliary report, never a book or full export."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        out(f'旧辅助清单未能清理（不影响同步结果）：{path}：{exc}')


def remote_info(value):
    value = value.strip().rstrip('/')
    m = re.fullmatch(r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)?([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)', value)
    if not m:
        raise ValueError('请输入 GitHub HTTPS/SSH 仓库地址，或 owner/repo；不要输入密码或 Token。')
    owner, repo = m.groups()
    repo = repo.removesuffix('.git')
    if not repo or repo in ('.', '..'):
        raise ValueError('仓库名称无效')
    url = value if value.startswith(('https://', 'git@', 'ssh://')) else f'https://github.com/{owner}/{repo}.git'
    return url, owner, repo

def overlaps(a,b):
    return a == b or a in b.parents or b in a.parents

def file_stamp(p):
    s = p.stat()
    return [s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_dev, s.st_ino]

def hash_stream(f, target=None, progress=None):
    h = hashlib.sha256()
    first = b''
    total = 0
    while True:
        b = f.read(4*MIB)
        if not b:
            break
        if not total:
            first = b[:256]
        total += len(b)
        h.update(b)
        if target is not None:
            target.write(b)
        if progress is not None: progress(total)
    return h.hexdigest(), total, first


class FileProgress:
    """Local file byte progress, deliberately separate from Git pack transfer."""
    def __init__(self, label, size):
        self.label=label; self.size=size; self.last=-1; self.when=0
        self.tty=sys.stdout.isatty(); self.start=time.monotonic()
        out(label)
    def __call__(self, done):
        percent=min(100, int(done*100/max(1,self.size))) if self.size else 100
        now=time.monotonic()
        if percent==self.last: return
        if percent!=100 and self.last>=0 and (percent-self.last<5 or now-self.when<0.2): return
        self.last=percent; self.when=now
        elapsed=max(now-self.start,0.001)
        bar='='*(percent//5)+'-'*(20-percent//5)
        line=f'    [{bar}] {percent:3d}%  {done/MIB:.2f}/{self.size/MIB:.2f} MiB  {done/MIB/elapsed:.2f} MiB/s'
        if self.tty: print('\r'+line, end='\n' if percent==100 else '', flush=True)
        else: out(line)
    def finish(self):
        self(self.size)



# Git sends progress on stderr, often separated by carriage returns rather
# than newlines. A single compressed object has no announced byte total.
GIT_PHASE = re.compile(r'(?:^|\s)(Receiving objects|Unpacking objects|Resolving deltas|Enumerating objects|Counting objects|Compressing objects|Writing objects|Total)[: ]', re.I)
GIT_BYTES = re.compile(r'(?<![\w.])(\d+(?:[.,]\d+)?)\s*(bytes?|[KMGT]i?B)(?![\w/])', re.I)
GIT_SPEED = re.compile(r'\d+(?:[.,]\d+)?\s*(?:bytes?|[KMGT]i?B)/s', re.I)


def latest_git_report(log, previous=''):
    """Keep the latest recognizable phase, including byte-only progress."""
    for line in reversed(re.split(r'[\r\n]+', log)):
        if GIT_PHASE.search(line):
            return line.strip()
    return previous


def git_progress_details(report):
    """Return (object percent or None, phase, actual reported pack metrics).

    Never convert compressed pack bytes into an ebook byte percentage.
    """
    m=GIT_PHASE.search(report)
    if not m: return None,'连接服务器',''
    phase=m.group(1).lower()
    labels={'receiving objects':'接收对象包','unpacking objects':'解包',
            'resolving deltas':'解析增量','enumerating objects':'服务器枚举',
            'counting objects':'服务器计数','compressing objects':'服务器压缩',
            'writing objects':'发送对象包','total':'对象包准备/传输'}
    received=phase in ('receiving objects','unpacking objects','writing objects')
    count=re.search(r'(\d+)%\s*\(\s*(\d+)\s*/\s*(\d+)\s*\)',report)
    # Object counts are Git pack metrics, not file counts or byte percentages.
    pct=min(100,int(count.group(1))) if received and count else None
    metrics=[]
    if received:
        size=GIT_BYTES.search(report); speed=GIT_SPEED.search(report)
        if size: metrics.append(size.group(0).replace(' ',''))
        if speed: metrics.append(speed.group(0).replace(' ',''))
        if count: metrics.append(f'{count.group(2)}/{count.group(3)}对象')
    return pct,labels.get(phase,'Git 传输'), ' '.join(metrics)


class BatchProgress:
    """Two physical terminal lines. Only the main thread writes the display.

    File progress uses actual HTTP bytes or Git-reported pack progress;
    overall progress counts processed objects (including failures), not bytes.
    """
    def __init__(self, total):
        self.total=total; self.done=0; self.ok=0; self.failed=0
        self.active={}; self.lock=threading.Lock(); self.start=time.monotonic()
        self.tty=bool(sys.stdout.isatty()) and os.environ.get('TERM')!='dumb'
        self.drawn=False; self.last=0.; self.focus=None

    def stage(self, oid, name, n=0, expected=None, idle=0, path='', git_report=''):
        with self.lock:
            old=self.active.get(oid)
            started=old[4] if old and old[0]==name and n>=old[1] else time.monotonic()
            self.active[oid]=(name,n,expected,idle,started,path,git_report)

    def complete(self, oid, success):
        with self.lock:
            self.active.pop(oid,None); self.done+=1
            if success: self.ok+=1
            else: self.failed+=1

    @staticmethod
    def columns(s):
        return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in ('W','F') else 1 for c in s)

    @classmethod
    def fit(cls,s,width):
        # File names are untrusted. Prevent control sequences and line breaks.
        s=''.join(c if c.isprintable() else '?' for c in s)
        if cls.columns(s)<=width: return s
        if width<=0: return ''
        result=''; used=0
        for c in s:
            w=cls.columns(c)
            if used+w>width-1: break
            result+=c; used+=w
        return result+'…'

    @staticmethod
    def bar(pct, length=12, tick=0):
        if pct is None:
            # An indeterminate animation is not a fabricated completion rate.
            pos=int(tick)%max(1,2*(length-1)); pos=min(pos,2*(length-1)-pos)
            return '['+''.join('=' if i==pos else '-' for i in range(length))+']'
        fill=min(length,max(0,int(pct*length/100)))
        return '['+'='*fill+'-'*(length-fill)+']'

    def clear(self):
        if self.tty and self.drawn:
            # Cursor is on the second line. Clear both before normal output.
            print('\r\x1b[2K\x1b[1A\r\x1b[2K',end='',flush=True)
            self.drawn=False

    def render(self, final=False):
        now=time.monotonic()
        if not final and self.last and now-self.last<(0.18 if self.tty else 10): return
        with self.lock:
            active=dict(self.active); done=self.done; ok=self.ok; failed=self.failed
        pct=done*100/max(1,self.total)
        elapsed=int(now-self.start)
        http=sum(a[0]=='HTTP' for a in active.values())
        git=sum(a[0]=='Git' for a in active.values())
        waiting=sum(a[0]=='等待Git' for a in active.values())
        queued=max(0,self.total-done-len(active))
        width=max(1,shutil.get_terminal_size((100,24)).columns-1) if self.tty else 180
        # Keep the same file visible until it finishes or stops transferring.
        # Prefer an actual transfer over a worker merely waiting for Git.
        rank=lambda a: (0 if a[0]=='HTTP' and a[1]>0 else
                        1 if a[0]=='Git' and git_progress_details(a[6])[2] else
                        2 if a[0] in ('HTTP','Git') else 3 if a[0]=='校验' else 4)
        if active:
            best=min(active,key=lambda k:(rank(active[k]),active[k][4]))
            if self.focus not in active or rank(active[best])<rank(active[self.focus]): self.focus=best
        else: self.focus=None
        if final:
            current=f'当前文件：对象获取'+('结束' if done==self.total else '中止')+f'（成功 {ok} / 失败 {failed}）'
        elif self.focus is None:
            current='当前文件：等待任务启动 / 调度'
        else:
            stage,n,expected,idle,started,path,report=active[self.focus]
            title=path.rsplit('/',1)[-1] or self.focus[:12]
            fp=None; detail=''
            if stage=='HTTP':
                if expected is not None:
                    fp=min(100,n*100/max(1,expected)) if expected else 100
                    detail=f'{n/MIB:.1f}/{expected/MIB:.1f}MiB'
                else: detail=f'{n/MIB:.1f}MiB / 大小未知'
                if n: detail+=f' {n/MIB/max(now-started,0.1):.1f}MiB/s'
                if not n and expected is None: detail='连接中 / 等待响应'
            elif stage=='Git':
                # This is Git's object count, never the ebook byte percentage.
                fp,phase,metrics=git_progress_details(report)
                duration=int(max(0,now-started))
                detail=phase+(' '+metrics if metrics else '')+f' {duration}s'
                if idle>=5: detail+=f' 静默{idle}s'
            elif stage=='等待Git': detail='等待备用 Git 传输通道'
            else: detail='正在校验 / 读取缓存'
            indicator=(f'{fp:5.1f}%'+('对象' if stage=='Git' else '') if fp is not None else '  --%')
            tick=int((now-started)*4)
            prefix=f'当前 [{stage}] {self.bar(fp,tick=tick)} {indicator} {detail}'
            # Preserve numeric progress before the long name on narrow terminals.
            if self.columns(prefix)+3>width:
                prefix=f'当前 {stage} {self.bar(fp,6,tick)} {indicator}'
                if stage=='Git':
                    _,phase,metrics=git_progress_details(report)
                    prefix+=(' '+metrics if metrics else ' '+phase)+f' {int(max(0,now-started))}s'
                elif stage=='HTTP' and expected is not None: prefix+=f' {n/MIB:.1f}/{expected/MIB:.1f}MiB'
            if self.columns(prefix)+3>width:
                if stage=='Git': prefix=f'当前 Git {indicator} {int(max(0,now-started))}s'
                else: prefix=f'当前 {stage} {indicator}'
            room=width-self.columns(prefix)-3
            current=prefix+(' | '+self.fit(title,room) if room>0 else '')
        total=f'总进度 {self.bar(pct)} {pct:5.1f}% {done}/{self.total} | 成功{ok} 失败{failed}'
        if not final: total+=f' | H{http} G{git} W{waiting} Q{queued}'
        total+=f' | {elapsed//60:02d}:{elapsed%60:02d}'
        if self.columns(total)>width:
            total=f'总 {self.bar(pct,8)} {pct:.1f}% {done}/{self.total} OK{ok} F{failed}'
        if self.columns(total)>width: total=f'总 {pct:.1f}% {done}/{self.total} OK{ok} F{failed}'
        current=self.fit(current,width); total=self.fit(total,width)
        if self.tty:
            self.clear()
            print(current+'\n'+total,end='\n' if final else '',flush=True)
            self.drawn=not final
        else:
            out(current); out(total)
        self.last=now


class StageDisplay:
    """Shared two-line renderer for synchronous scan, preparation and Git I/O."""
    def __init__(self):
        self.tty=bool(sys.stdout.isatty()) and os.environ.get('TERM')!='dumb'
        self.drawn=False; self.last=0.; self.start=time.monotonic()
    def clear(self):
        if self.tty and self.drawn:
            print('\r\x1b[2K\x1b[1A\r\x1b[2K',end='',flush=True)
            self.drawn=False
    def show(self,current,total,*,force=False,final=False):
        now=time.monotonic()
        if not (force or final) and self.last and now-self.last<(0.18 if self.tty else 15): return
        width=max(1,shutil.get_terminal_size((100,24)).columns-1) if self.tty else 180
        current=BatchProgress.fit(current,width); total=BatchProgress.fit(total,width)
        if self.tty:
            self.clear()
            print(current+'\n'+total,end='\n' if final else '',flush=True)
            self.drawn=not final
        else: out(current); out(total)
        self.last=now
    def elapsed(self):
        n=int(time.monotonic()-self.start)
        return f'{n//60:02d}:{n%60:02d}'


def upload_total(overall):
    done,total,batch=overall
    pct=done*100/max(1,total)
    return f'总进度 {BatchProgress.bar(pct)} {pct:5.1f}% {done}/{total} | 已确认或跳过 {done} | 本批 {batch} 待确认'


def local_line(stage,name,done,size):
    pct=min(100,100*done/max(1,size)) if size else 100
    return f'当前 [{stage}] {BatchProgress.bar(pct)} {pct:5.1f}% {done/MIB:.2f}/{size/MIB:.2f}MiB | {name}'


def transfer_summary(label, rows):
    out(f'\n{label}：{len(rows)} 个文件，{sum(size for _,size in rows)/MIB:.2f} MiB')
    for i,(name,size) in enumerate(rows,1): out(f'  [{i}/{len(rows)}] {name} ({size/MIB:.2f} MiB)')

def walk(root):
    def fail(e):
        raise e
    for folder, dirs, names in os.walk(root, onerror=fail, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != '.git' and not (Path(folder)/d).is_symlink() and not getattr(Path(folder)/d,'is_junction',lambda: False)())
        for name in sorted(names):
            p = Path(folder)/name
            if p.suffix.lower() in FORMATS and not p.is_symlink() and p.is_file():
                yield p

def name_key(s):
    return unicodedata.normalize('NFC',s).casefold()

def trim_bytes(s, maxlen):
    return s.encode('utf-8')[:maxlen].decode('utf-8', 'ignore')

def choose_name(original, digest, used):
    name = unicodedata.normalize('NFC', original.split('/')[-1])
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip(' .') or 'book'
    stem, ext = os.path.splitext(name)
    if re.fullmatch(r'(?i:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])', stem.split('.')[0]) or name.startswith('.'):
        stem = '_' + stem
    stem = trim_bytes(stem, 180-len(ext.encode('utf-8'))).rstrip(' .') or 'book'
    candidate = stem+ext
    i=0
    while name_key(candidate) in used:
        i+=1
        suffix=f'__{digest[:16]}' + (f'_{i}' if i>1 else '')
        candidate=trim_bytes(stem,180-len((suffix+ext).encode('utf-8'))).rstrip(' .')+suffix+ext
    used.add(name_key(candidate))
    return candidate

@dataclass(frozen=True)
class Entry:
    path: str
    oid: str
    size: int | None
    sha: str

@dataclass(frozen=True)
class Local:
    path: Path
    sha: str
    size: int
    stamp: list
    oid: str

class Store:
    def __init__(self, cfg, refresh=False):
        self.cfg=cfg
        self.url,self.owner,self.repo=remote_info(cfg['remote'])
        self.branch=cfg['branch']
        self.ref='refs/heads/'+self.branch
        self.remote_ref='refs/library-sync/trusted/'+self.branch
        self.pending_ref='refs/library-sync/pending/'+self.branch
        self.cache=path_input(cfg['cache'])
        self.state=self.cache.parent / (self.cache.name+'.sync-state')
        self.csv=path_input(cfg['csv'])
        self.report=self.csv.with_name(self.csv.stem+'_同步计划.csv')
        self.roots=[path_input(x) for x in cfg['sources']]
        self.dest=path_input(cfg['download'])
        self.saved=load_json(self.state/'hashes.json', {}) if not refresh else {}
        if not isinstance(self.saved,dict): self.saved={}
        self.blobs=self.saved.get('blobs',{})
        self.local=self.saved.get('local',{})
        if not isinstance(self.blobs,dict): self.blobs={}
        if not isinstance(self.local,dict): self.local={}
        self.refresh=refresh
        self.author=None
        self.uploaded=[]; self.downloaded=[]; self.skipped_concurrent=[]
        self.env=os.environ.copy()
        self.env['GIT_NO_LAZY_FETCH']='1'
        self.env['GIT_HTTP_LOW_SPEED_LIMIT']='1024'
        self.env['GIT_HTTP_LOW_SPEED_TIME']='60'
        self.env['GIT_TERMINAL_PROMPT']='0'
        self.filter_checked=False
        self.stop=threading.Event()
        self.git_download_lock=threading.Lock()
        self.raw_unavailable=threading.Event()
        self.batch_progress=None
        self.failed=[]
        self.scan_failed=[]
        self.lfs_skipped=[]
        # Avoid inherited IDE Git index/worktree overrides.
        for key in ('GIT_DIR','GIT_WORK_TREE','GIT_INDEX_FILE','GIT_COMMON_DIR','GIT_OBJECT_DIRECTORY','GIT_ALTERNATE_OBJECT_DIRECTORIES','GIT_NAMESPACE'):
            self.env.pop(key,None)

    def call(self,*args, data=None, infile=None, extra=None, check=True, timeout=300):
        env=self.env.copy(); env.update(extra or {})
        p=subprocess.run(['git','--no-lazy-fetch','-C',str(self.cache),*args],input=data,stdin=infile,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env,timeout=timeout)
        if check and p.returncode:
            raise GitError(f'Git {args[0]} 失败: {text(p.stderr) or text(p.stdout)}')
        return p

    def git(self,*args,**kw):
        return self.call(*args,**kw).stdout

    def network(self,*args, config=(), attempts=3, idle=GIT_IDLE, deadline=GIT_DEADLINE, status=None, transfer_status=None, overall=None, label=None):
        # Background object workers already have the download dashboard. All
        # other network operations use the same two-line style on the main thread.
        if status or transfer_status:
            return self._network(*args,config=config,attempts=attempts,idle=idle,deadline=deadline,status=status,transfer_status=transfer_status)
        display=StageDisplay(); attempt=1
        label=label or {'fetch':'获取云端索引','push':'上传对象包'}.get(args[0],'Git '+args[0])
        def total_line():
            return upload_total(overall) if overall is not None else f'总体：{label} | 尝试 {attempt}/{attempts} | {display.elapsed()}'
        def report_progress(seconds,report):
            pct,phase,metrics=git_progress_details(report)
            if args[0]=='push' and phase.startswith('服务器'): phase=phase.replace('服务器','本地',1)
            indicator=f'{pct:5.1f}%对象' if pct is not None else '  --%'
            bar=BatchProgress.bar(pct,tick=int(time.monotonic()*4))
            detail=' '.join(x for x in (phase,metrics,f'静默{seconds}s' if seconds>=5 else '',display.elapsed()) if x)
            display.show(f'当前 [{label}] {bar} {indicator} {detail}',total_line())
        def on_attempt(i):
            nonlocal attempt
            attempt=i
            display.show(f'当前 [{label}] 连接服务器（尝试 {i}/{attempts}）',total_line(),force=True)
        def on_retry(seconds):
            display.show(f'当前 [{label}] 网络异常，{seconds}秒后重试',total_line(),force=True)
        try:
            self._network(*args,config=config,attempts=attempts,idle=idle,deadline=deadline,transfer_status=report_progress,attempt_notice=on_attempt,retry_notice=on_retry)
        except BaseException:
            display.show(f'当前 [{label}] 未完成',total_line(),final=True)
            raise
        else:
            # A successful git push still requires remote commit confirmation.
            display.show(f'当前 [{label}] Git 命令完成'+('，等待远端确认' if args[0]=='push' else ''),total_line(),final=True)
        finally: display.clear()

    def _network(self,*args, config=(), attempts=3, idle=GIT_IDLE, deadline=GIT_DEADLINE, status=None, transfer_status=None, attempt_notice=None, retry_notice=None):
        # A separate process group allows Ctrl+C and timeouts to stop Git helpers too.
        for i in range(1,attempts+1):
            if self.stop.is_set(): raise GitError('任务已取消')
            if attempt_notice: attempt_notice(i)
            if transfer_status: transfer_status(0,'')
            elif status: status(0)
            else: out(f'Git {args[0]}（尝试 {i}/{attempts}）')
            kw={'creationflags':subprocess.CREATE_NEW_PROCESS_GROUP} if os.name=='nt' else {'start_new_session':True}
            env=self.env.copy()
            if transfer_status:
                # Avoid Git's delayed progress and locale-dependent phase names.
                env.update({'GIT_PROGRESS_DELAY':'0','LC_ALL':'C'})
            p=subprocess.Popen(['git','--no-lazy-fetch','-C',str(self.cache),*config,*args],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,env=env,**kw)
            q=queue.Queue(); log=''; decoder=codecs.getincrementaldecoder('utf-8')(errors='replace')
            def reader(proc, messages):
                try:
                    while True:
                        chunk=proc.stdout.read1(4096)
                        if not chunk: break
                        messages.put(chunk)
                finally: messages.put(None)
            t=threading.Thread(target=reader,args=(p,q),daemon=True); t.start()
            start=last=time.monotonic(); heartbeat=start; reason=''; report=''
            try:
                while True:
                    now=time.monotonic()
                    if self.stop.is_set(): reason='任务已取消'; break
                    if now-last>idle or now-start>deadline: reason='Git timeout：长时间无输出或超过本次传输时限'; break
                    try: chunk=q.get(timeout=0.5)
                    except queue.Empty:
                        if transfer_status: transfer_status(int(now-last),report)
                        elif status: status(int(now-last))
                        elif now-heartbeat>=15:
                            out(f'  Git {args[0]} 尚在运行，距上次输出 {int(now-last)} 秒'); heartbeat=now
                        continue
                    if chunk is None: break
                    last=time.monotonic(); msg=decoder.decode(chunk); log=(log+msg)[-262144:]
                    if transfer_status:
                        report=latest_git_report(log[-4096:],report)
                        transfer_status(0,report)
                    elif status: status(0)
                    else: print(msg if sys.stdout.isatty() else msg.replace('\r','\n'),end='',flush=True)
                if reason: stop_process(p)
                rc=p.wait(timeout=10)
            except BaseException:
                stop_process(p); raise
            finally:
                t.join(timeout=3)
                if not t.is_alive(): p.stdout.close()
            if not reason and rc==0: return
            log=(log+'\n'+reason).strip()
            if i==attempts or self.stop.is_set() or PERMANENT.search(log) or not TRANSIENT.search(log):
                raise GitError('Git 操作未确认成功；待推送提交（如有）保留。\n'+log[-1800:])
            if retry_notice: retry_notice(i*3)
            elif not status and not transfer_status: out(f'临时网络异常，{i*3} 秒后重试。')
            if self.stop.wait(i*3): raise GitError('任务已取消')

    def init(self):
        if not shutil.which('git'):
            raise RuntimeError('未找到 Git。请安装 Git 并重启 PyCharm；macOS 可执行 xcode-select --install。')
        if subprocess.run(['git','check-ref-format',self.ref],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode:
            raise ValueError('分支名无效')
        if not self.roots:
            raise ValueError('至少设置一个源目录')
        for p in self.roots+[self.dest]:
            if overlaps(p,self.cache) or overlaps(p,self.state):
                raise ValueError(f'书库/下载目录不能与 Git 缓存或状态目录重叠: {p}')
        if any(overlaps(self.csv,p) for p in (self.cache,self.state)):
            raise ValueError('CSV 必须在缓存和状态目录之外')
        if not self.cache.exists() or (self.cache.is_dir() and not any(self.cache.iterdir())):
            self.cache.parent.mkdir(parents=True,exist_ok=True)
            seed=self.cfg.get('seed','')
            if seed:
                seed=path_input(seed)
                if overlaps(seed,self.cache) or any(overlaps(seed,r) for r in self.roots+[self.dest]):
                    raise ValueError('旧 Git 仓库不能与缓存或书库重叠')
                p=subprocess.run(['git','-C',str(seed),'remote','get-url','origin'],stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=self.env)
                if p.returncode or remote_info(text(p.stdout))[1:]!=(self.owner,self.repo):
                    raise ValueError('旧仓库 origin 与目标仓库不一致')
                out('使用旧 Git 仓库为本地缓存提供对象（不修改旧仓库）。')
                subprocess.run(['git','clone','--bare','--local',str(seed),str(self.cache)],check=True,env=self.env)
                self.git('remote','set-url','origin',self.url)
                # bare clones normally have no fetch refspec; use explicit refspec below.
            else:
                self.cache.mkdir(exist_ok=True)
                self.git('init','--bare')
                self.git('remote','add','origin',self.url)
        if text(self.git('rev-parse','--is-bare-repository'))!='true':
            raise ValueError('缓存路径必须是独立的 bare Git 仓库；旧工作仓库请填到 seed。')
        existing=text(self.git('remote','get-url','origin'))
        pushurl=text(self.git('remote','get-url','--push','origin'))
        if remote_info(existing)[1:]!=(self.owner,self.repo) or remote_info(pushurl)[1:]!=(self.owner,self.repo):
            raise ValueError('缓存远端地址不匹配，请使用另一个缓存目录')
        if existing!=self.url or pushurl!=self.url:
            raise ValueError('缓存中的远端协议/地址与配置不同，请核对后使用原地址或新缓存')
        self.state.mkdir(parents=True,exist_ok=True)
        if text(self.git('rev-parse','--show-object-format'))!='sha1':
            raise RuntimeError('本工具仅支持 GitHub 普通 SHA-1 Git 对象仓库。')
        self.git('config','remote.origin.promisor','true')
        self.git('config','remote.origin.partialclonefilter','blob:none')
        self.git('config','protocol.version','2')
        self.git('config','gc.auto','0')
        self.git('config','maintenance.auto','false')
        # Disable delta search against potentially missing old blobs.
        self.git('config','pack.window','0')
        self.git('config','push.negotiate','false')

    def save(self):
        atomic_json(self.state/'hashes.json', {'blobs':self.blobs,'local':self.local})

    def rev(self,ref):
        p=self.call('rev-parse','--verify',ref,check=False)
        return text(p.stdout) if p.returncode==0 else None

    def ancestor(self,a,b):
        if not a: return True
        if not b: return False
        p=self.call('merge-base','--is-ancestor',a,b,check=False)
        if p.returncode not in (0,1): raise GitError(text(p.stderr))
        return p.returncode==0

    def ensure_filter(self):
        if self.filter_checked: return
        # Git silently falls back to a full fetch if the server does not advertise filter.
        # Verify protocol v2 capability before any fetch; do not fall back to full clone.
        fd, trace=tempfile.mkstemp(prefix='capability-',dir=self.state); os.close(fd)
        try:
            self.git('ls-remote','--exit-code','origin',self.ref,extra={'GIT_TRACE_PACKET':trace},timeout=60)
            lines=Path(trace).read_text(encoding='utf-8',errors='replace').splitlines()
            if not any(re.search(r'\bfetch=[^\r\n]*\bfilter\b',line) for line in lines):
                raise RuntimeError('远端没有公布 Git 部分克隆 filter 能力；为避免整库下载，已停止。')
            self.filter_checked=True
        finally: Path(trace).unlink(missing_ok=True)

    def fetch(self,overall=None):
        self.ensure_filter()
        # Exact branch only; no checkout, no force push. A non-fast-forward remote
        # update is detected by comparing with the previous fetched commit.
        previous=self.rev(self.remote_ref)
        # Fetch into a disposable ref first; never overwrite our last trusted ref.
        fetched='refs/library-sync/fetched/'+self.branch
        self.network('fetch','--filter=blob:none','--no-tags','--no-auto-gc','--progress','origin','+'+self.ref+':'+fetched,overall=overall,label='确认远端提交' if overall is not None else '获取云端索引')
        current=self.rev(fetched)
        if not current: raise RuntimeError('远端分支不存在；请先在 GitHub 初始化该分支（例如添加 README）。')
        if previous and not self.ancestor(previous,current):
            raise RuntimeError('远端历史发生重写；为安全起见已停止。请核实仓库后使用新的独立缓存。')
        self.git('update-ref',self.remote_ref,current,previous or ('0'*len(current)))
        return current

    def cached_blob(self,oid):
        row=self.blobs.get(oid)
        if isinstance(row,list) and len(row)==3 and isinstance(row[0],int) and row[0]>=0 and re.fullmatch(r'[0-9a-f]{64}',str(row[1])) and isinstance(row[2],bool):
            return row
        return None

    def object_size(self,oid):
        p=self.call('cat-file','-s',oid,check=False)
        return int(text(p.stdout)) if p.returncode==0 else None

    def blob_digest(self,oid,size,target=None,progress=None,force=False):
        old=self.cached_blob(oid)
        if target is None and not force and old and old[0]==size: return old[1],old[2]
        p=subprocess.Popen(['git','--no-lazy-fetch','-C',str(self.cache),'cat-file','blob',oid],stdout=subprocess.PIPE,stderr=None,env=self.env)
        sha=hashlib.sha256(); gh=hashlib.sha1(); gh.update(f'blob {size}\0'.encode('ascii')); n=0; first=b''
        try:
            while True:
                b=p.stdout.read(4*MIB)
                if not b: break
                if not n: first=b[:256]
                n+=len(b); sha.update(b); gh.update(b)
                if target is not None: target.write(b)
                if progress: progress(n)
            if p.wait()!=0 or n!=size or gh.hexdigest()!=oid: raise GitError('Git Blob 内容或长度校验失败')
        except BaseException:
            if p.poll() is None: p.kill()
            p.wait(); raise
        finally: p.stdout.close()
        h=sha.hexdigest(); lfs=size<2048 and first.startswith(b'version https://git-lfs.github.com/spec/v1\n') and b'oid sha256:' in first
        self.blobs[oid]=[size,h,lfs]
        return h,lfs

    def entries(self,commit,quiet=False):
        # ls-tree -l would query blob sizes and could download every missing object!
        if not commit: return []
        rows=[]; skipped=[]; refs=[]
        for line in self.git('ls-tree','-r','-z',commit).split(b'\0'):
            if not line: continue
            meta,raw=line.split(b'\t',1); mode,typ,oid=meta.decode('ascii').split()
            if typ!='blob' or mode not in ('100644','100755'): continue
            try: path=raw.decode('utf-8')
            except UnicodeDecodeError: skipped.append('非 UTF-8 文件名'); continue
            if Path(path).suffix.lower() not in FORMATS: continue
            refs.append((path,oid))
        unknown=list(dict.fromkeys(oid for _,oid in refs if self.cached_blob(oid) is None))
        # One local metadata query; never fetch missing blobs in the background.
        if unknown:
            check=self.git('cat-file','--batch-check=%(objectname) %(objecttype) %(objectsize)',data=('\n'.join(unknown)+'\n').encode('ascii'))
            for line in check.decode('ascii').splitlines():
                cols=line.split()
                if len(cols)==3 and cols[1]=='blob': self.blob_digest(cols[0],int(cols[2]))
        for path,oid in refs:
            old=self.cached_blob(oid)
            if old and old[2]: skipped.append(path+' (LFS 指针)'); continue
            rows.append(Entry(path,oid,old[0] if old else None,old[1] if old else ''))
        if not quiet: out(f'云端目录索引：{len(rows)} 个文件；已有 SHA-256：{sum(bool(e.sha) for e in rows)}；仅索引未读正文：{sum(not e.sha for e in rows)}。')
        if skipped and not quiet: out(f'跳过 {len(skipped)} 个 LFS 指针或非法编码路径。')
        return rows

    def local_hash(self,p,progress_label=None,progress_callback=None):
        stamp=file_stamp(p); key=str(p.resolve()); old=self.local.get(key)
        if isinstance(old,list) and len(old)==4 and old[0]==stamp and re.fullmatch(r'[0-9a-f]{64}',str(old[1])) and re.fullmatch(r'[0-9a-f]{40}',str(old[2])) and isinstance(old[3],bool):
            h,oid,lfs=old[1:]; self.blobs[oid]=[stamp[0],h,lfs]; return h,oid,stamp,lfs
        progress=progress_callback or (FileProgress(progress_label,stamp[0]) if progress_label else None)
        sha=hashlib.sha256(); gh=hashlib.sha1(); gh.update(f'blob {stamp[0]}\0'.encode('ascii')); n=0; first=b''
        with p.open('rb') as f:
            while True:
                b=f.read(4*MIB)
                if not b: break
                if not n: first=b[:256]
                sha.update(b); gh.update(b); n+=len(b)
                if progress: progress(n)
        if isinstance(progress,FileProgress): progress.finish()
        if n!=stamp[0] or file_stamp(p)!=stamp: raise RuntimeError(f'文件读取期间发生变化: {p}')
        h,oid=sha.hexdigest(),gh.hexdigest()
        lfs=n<2048 and first.startswith(b'version https://git-lfs.github.com/spec/v1\n') and b'oid sha256:' in first
        self.local[key]=[stamp,h,oid,lfs]; self.blobs[oid]=[n,h,lfs]
        return h,oid,stamp,lfs

    def scan(self, entries):
        files={}; candidates={}; blocked=set(); oversized=[]; sensitive=[]; seen_paths=set(); count=0
        paths=[]; display=StageDisplay()
        try:
            for root in dict.fromkeys(self.roots+[self.dest]):
                if not root.is_dir():
                    if root==self.dest and root not in self.roots: continue
                    raise RuntimeError(f'书库目录不存在或未连接: {root}')
                for p in walk(root):
                    canonical=p.resolve()
                    if canonical in seen_paths: continue
                    seen_paths.add(canonical); paths.append((root,p))
                    display.show(f'当前 [扫描目录] {p.name}',f'总体：已发现 {len(paths)} 个候选文件 | {display.elapsed()}')
            total=len(paths)
            def scan_total(done):
                pct=100*done/max(1,total) if total else 100
                return f'总进度 {BatchProgress.bar(pct)} {pct:5.1f}% {done}/{total} | 本地扫描 | {display.elapsed()}'
            for root,p in paths:
                count+=1
                try:
                    size=p.stat().st_size
                    if size>LIMIT: oversized.append(p); continue
                    display.show(f'当前 [检查缓存] {p.name}',scan_total(count-1))
                    h,oid,stamp,lfs=self.local_hash(p,progress_callback=lambda n: display.show(local_line('计算指纹',p.name,n,size),scan_total(count-1)))
                except (OSError,RuntimeError) as exc:
                    self.scan_failed.append((str(p),str(exc))); display.clear(); out(f'本地读取失败：{p.name}：{exc}'); continue
                if lfs: display.clear(); out('跳过本地 Git LFS 指针：'+p.name); continue
                private=any(x.casefold() in p.name.casefold() for x in SENSITIVE)
                if private: sensitive.append(p); blocked.add(oid)
                f=Local(p,h,size,stamp,oid); files.setdefault(oid,f)
                if root in self.roots and not private: candidates.setdefault(oid,f)
                if count%100==0: self.save()
            display.show(f'当前：本地扫描完成（读取失败 {len(self.scan_failed)}）',scan_total(count),final=True)
        finally: display.clear()
        return files,{oid:f for oid,f in candidates.items() if oid not in blocked},oversized,sensitive,count

    def export(self, entries):
        # Both formats use the same verified rows. Never replace a complete
        # export with an incomplete one.
        entries=[e for e in entries if not (self.cached_blob(e.oid) or [0,'',False])[2]]
        known=[e for e in entries if e.sha]; missing=[e for e in entries if not e.sha]
        partial=self.csv.with_name(self.csv.stem+'_已核验部分.csv')
        missing_csv=self.csv.with_name(self.csv.stem+'_待核验指纹.csv')
        target=partial if missing else self.csv
        json_target=target.with_suffix('.json')
        # Fixed filenames: each export atomically replaces its previous version.
        # Do not create historical .bak copies.
        branch='refs/heads/'+quote(self.branch,safe='/') if '/' in self.branch else quote(self.branch,safe='')
        raw=f'https://raw.githubusercontent.com/{self.owner}/{self.repo}/{branch}/'
        rows=[{'sha256':e.sha,'filename':e.path.split('/')[-1],'provider':'GitHub','url':raw+quote(e.path,safe='/'),'password':'','path':e.path,'linkType':'direct'} for e in known]
        write_csv(target,FIELDS,rows)
        # LinkImport expects a plain array of resource objects, not a library backup.
        # atomic_json writes UTF-8 without BOM and replaces only a complete file.
        atomic_json(json_target,rows)
        if missing:
            write_csv(missing_csv,['path','git_blob_oid','url'],({'path':e.path,'git_blob_oid':e.oid,'url':raw+quote(e.path,safe='/')} for e in missing))
            out(f'已导出 {len(known)}/{len(entries)} 条已核验链接：{target}')
            out(f'已导出部分 JSON（仅已核验记录）：{json_target}')
            out(f'另有 {len(missing)} 个云端文件无本地 SHA-256，未获得可核验内容、未伪造指纹。原完整 CSV / JSON 不覆盖。待核验：{missing_csv}')
        else:
            out(f'已导出完整 {len(known)} 条云端文件链接：{target}')
            out(f'已导出完整 {len(known)} 条 JSON 下载链接：{json_target}')
            # Remove only the known auxiliary reports after both complete exports succeed.
            for report in (partial,partial.with_suffix('.json'),missing_csv):
                remove_stale_report(report)
        self.save()

    def object_stage(self,e,name,n=0,expected=None,idle=0,git_report=''):
        if self.batch_progress is not None:
            self.batch_progress.stage(e.oid,name,n,expected,idle,e.path,git_report)

    def raw_blob(self,e):
        # HTTP first: immutable commit URL, no Git negotiation. Reject changed or corrupt content.
        commit=self.rev(self.remote_ref)
        if not commit or not re.fullmatch(r'[0-9a-f]{40}',commit) or not re.fullmatch(r'[0-9a-f]{40}',e.oid):
            raise GitError('缺少可信提交或 Blob 指纹')
        url=f'https://raw.githubusercontent.com/{self.owner}/{self.repo}/{commit}/'+quote(e.path,safe='/')
        fd,tmp=tempfile.mkstemp(prefix='raw-v5-',suffix='.part',dir=self.state); tmp=Path(tmp)
        start=time.monotonic(); n=0
        self.object_stage(e,'HTTP')
        try:
            with os.fdopen(fd,'wb') as f:
                with urlopen(Request(url,headers={'Accept-Encoding':'identity','User-Agent':'LibraryGitSync/5.0.3'}),timeout=HTTP_TIMEOUT) as response:
                    if not response.geturl().startswith('https://raw.githubusercontent.com/'):
                        raise GitError('Raw 下载跳转至非预期地址')
                    length=response.headers.get('Content-Length'); expected=int(length) if length and length.isdecimal() else None
                    if expected is not None and expected>LIMIT: raise GitError('Raw 对象超过普通 Git 文件上限')
                    if expected is not None and shutil.disk_usage(self.state).free<expected+MIB: raise OSError('Git 缓存剩余空间不足')
                    self.object_stage(e,'HTTP',0,expected if expected is not None else e.size)
                    read=getattr(response,'read1',response.read)
                    while True:
                        if self.stop.is_set(): raise GitError('任务已取消')
                        if time.monotonic()-start>HTTP_DEADLINE: raise TimeoutError('单文件 HTTP 传输超时')
                        chunk=read(256*1024)
                        if not chunk: break
                        n+=len(chunk)
                        if n>LIMIT: raise GitError('Raw 对象超过普通 Git 文件上限')
                        f.write(chunk)
                        self.object_stage(e,'HTTP',n,expected if expected is not None else e.size)
                    if expected is not None and n!=expected: raise GitError('Raw 下载长度不一致')
            if e.size is not None and n!=e.size: raise GitError('Raw 文件长度不匹配')
            self.object_stage(e,'校验')
            # Check both hashes before caching. Do not write an unverified object.
            sha=hashlib.sha256(); gh=hashlib.sha1(f'blob {n}\0'.encode('ascii'))
            with tmp.open('rb') as f:
                for chunk in iter(lambda:f.read(4*MIB),b''): sha.update(chunk); gh.update(chunk)
            if gh.hexdigest()!=e.oid or (e.sha and sha.hexdigest()!=e.sha): raise GitError('Raw 内容指纹不匹配，拒绝写入')
            with tmp.open('rb') as f: written=text(self.git('hash-object','-w','--stdin','--no-filters',infile=f))
            if written!=e.oid: raise GitError('Raw 缓存写入校验失败')
            if self.batch_progress is None: out(f'  HTTP 已校验：{e.path[:60]} ({n/MIB:.2f} MiB)')
        finally: tmp.unlink(missing_ok=True)

    def ensure_blob(self,e):
        if self.stop.is_set(): raise GitError('任务已取消')
        self.object_stage(e,'校验')
        size=self.object_size(e.oid); errors=[]
        if size is None and not self.raw_unavailable.is_set():
            for i in range(2):
                try:
                    self.raw_blob(e); break
                except HTTPError as exc:
                    errors.append(f'HTTP {exc.code}')
                    # Private repositories may require authenticated Git. 404 is
                    # ambiguous, so do not disable raw globally for a single path.
                    if exc.code in (401,403): self.raw_unavailable.set(); break
                    if exc.code==404: break
                except (GitError,OSError,ValueError,HTTPException) as exc: errors.append(str(exc))
                if i==0 and self.stop.wait(2): raise GitError('任务已取消')
            size=self.object_size(e.oid)
        if size is None:
            # Serialize Git fallback to avoid concurrent fetch/index-pack changes.
            # No native unbounded lazy-fetch; each request targets exactly one OID.
            self.object_stage(e,'等待Git')
            with self.git_download_lock:
                if self.stop.is_set(): raise GitError('任务已取消')
                size=self.object_size(e.oid)
                if size is None:
                    self.object_stage(e,'Git')
                    if self.batch_progress is None: out(f'  HTTP 未取得内容，尝试单对象 Git Fetch：{e.path[:70]}')
                    try:
                        self.network('fetch','--filter=blob:none','--no-tags','--no-auto-gc','--no-write-fetch-head','--recurse-submodules=no','--progress','origin',e.oid,config=('-c','fetch.negotiationAlgorithm=noop'),attempts=2,idle=45,deadline=600,transfer_status=(lambda seconds,report: self.object_stage(e,'Git',idle=seconds,git_report=report)) if self.batch_progress is not None else None)
                    except GitError as exc: errors.append(str(exc))
                    size=self.object_size(e.oid)
        if size is None: raise GitError('未取得指定文件对象：'+'; '.join(errors)[-1500:])
        if size>LIMIT or (e.size is not None and size!=e.size): raise GitError('云端文件长度超限或不一致')
        return size

    def parallel_objects(self,todo):
        # Workers acquire immutable objects; only main thread renders progress.
        pool=ThreadPoolExecutor(max_workers=WORKERS,thread_name_prefix='library-download')
        jobs={}; progress=BatchProgress(len(todo)); self.batch_progress=progress
        out('双行进度：HTTP 按文件字节；Git 按对象包报告，未知总字节时动态显示状态；总体按已处理对象计数。')
        try:
            for e in todo: jobs[pool.submit(self.ensure_blob,e)]=e
            remaining=set(jobs); progress.render()
            while remaining:
                done,remaining=wait(remaining,timeout=0.5,return_when=FIRST_COMPLETED)
                for future in done:
                    e=jobs[future]; progress.clear()
                    try: size=future.result()
                    except Exception as exc:
                        progress.complete(e.oid,False); yield e,None,str(exc)
                    else:
                        progress.complete(e.oid,True); yield e,size,None
                if remaining: progress.render()
        finally:
            progress.clear()
            try:
                self.stop.set()
                for job in jobs: job.cancel()
                pool.shutdown(wait=True)
            finally:
                self.batch_progress=None; self.stop.clear()
                progress.render(final=True)

    def identity(self):
        if self.author: return self.author
        n=text(self.call('config','user.name',check=False).stdout)
        e=text(self.call('config','user.email',check=False).stdout)
        if not n: n=prompt('Git 提交者姓名（可用昵称）')
        if not e: e=prompt('Git 提交邮箱（可用 GitHub noreply 邮箱）')
        if not n or not e or any(x in n+e for x in '\n\r\x00'):
            raise ValueError('提交者信息无效')
        self.author={'GIT_AUTHOR_NAME':n,'GIT_AUTHOR_EMAIL':e,'GIT_COMMITTER_NAME':n,'GIT_COMMITTER_EMAIL':e}
        return self.author

    def commit_additions(self,base, additions, expected_pending=None):
        # Only insert new blobs into an isolated temporary index, no checkout or filters.
        fd,tmp=tempfile.mkstemp(prefix='index-',dir=self.state); os.close(fd); os.unlink(tmp)
        env={'GIT_INDEX_FILE':tmp}
        try:
            self.git('read-tree',base,extra=env)
            data=b''.join(f'100644 {oid}\t{path}'.encode('utf-8')+b'\0' for path,oid in additions)
            self.git('update-index','-z','--index-info',data=data,extra=env)
            tree=text(self.git('write-tree','--missing-ok',extra=env))
            commit=text(self.git('commit-tree',tree,'-p',base,'-m',f'Library sync: add {len(additions)} files',extra=self.identity()))
            old=expected_pending or ('0'*len(commit))
            self.git('update-ref',self.pending_ref,commit,old)
            return commit
        finally: Path(tmp).unlink(missing_ok=True)

    def used_paths(self,base):
        used=set()
        for raw in self.git('ls-tree','-r','-z','--name-only',base).split(b'\0'):
            if raw:
                # Flat new files cannot collide with an existing directory either.
                used.add(name_key(raw.decode('utf-8','replace').split('/')[0]))
        return used

    def push_pending(self,commit,overall=None):
        self.network('push','--no-thin','--progress','origin',commit+':'+self.ref,overall=overall)
        # Confirm server state by fetching; if interrupted, pending ref survives.
        current=self.fetch(overall=overall)
        if not self.ancestor(commit,current): raise RuntimeError('未能确认远端包含本次提交，待提交引用保留。')
        self.git('update-ref','-d',self.pending_ref,commit)
        return current

    def resume(self,base, entries, allow):
        pending=self.rev(self.pending_ref)
        if not pending: return base,entries
        if self.ancestor(pending,base):
            self.git('update-ref','-d',self.pending_ref,pending)
            out('上次待推送提交已经在云端，已确认；本次不重复上传。'); return base,entries
        out('检测到上次尚未确认的本地提交。')
        if not allow:
            out('当前模式不上传，待推送提交保留。'); return base,entries
        parents=text(self.git('rev-list','--parents','-n','1',pending)).split()
        if len(parents)!=2: raise RuntimeError('待提交不是单父提交，停止以保护数据')
        parent=parents[1]
        # Ensure tool pending commit is strictly additive; refuse anything unexpected.
        delta=self.git('diff-tree','--no-commit-id','-r','--name-status','-z',parent,pending).split(b'\0')
        delta=[x for x in delta if x]
        if len(delta)%2 or any(delta[i]!=b'A' for i in range(0,len(delta),2)):
            raise RuntimeError('待提交包含非新增修改，拒绝自动重放')
        added_paths={delta[i].decode('utf-8') for i in range(1,len(delta),2)}
        additions=[e for e in self.entries(pending,quiet=True) if e.path in added_paths]
        if len(additions)!=len(added_paths): raise RuntimeError('待提交含不支持的文件，停止自动重放')
        for e in additions: out(f'  待恢复: {e.path}')
        if not confirm('确认恢复上述有权上传的文件？'):
            raise RuntimeError('已取消恢复，待提交保留')
        recovered=additions
        if self.ancestor(base,pending):
            base=self.push_pending(pending,overall=(0,len(recovered),len(recovered)))
        else:
            # Another device advanced the branch: replay only additions, dedup by SHA.
            known={e.oid for e in entries}; used=self.used_paths(base); replay=[]
            for e in additions:
                if e.oid not in known:
                    replay.append((choose_name(e.path,e.sha,used),e.oid)); known.add(e.oid)
            if not replay:
                self.git('update-ref','-d',self.pending_ref,pending)
                out('待上传内容已由其他设备上传，全部跳过。')
                return base,entries
            by_oid={e.oid:e for e in additions}
            recovered=[Entry(path,oid,by_oid[oid].size,by_oid[oid].sha) for path,oid in replay]
            self.git('update-ref','refs/library-sync/recovery/'+pending,pending)
            commit=self.commit_additions(base,replay,pending)
            base=self.push_pending(commit,overall=(0,len(recovered),len(recovered)))
        self.uploaded.extend((e.path,e.size) for e in recovered)
        transfer_summary('已恢复并确认上传',[(e.path,e.size) for e in recovered])
        entries=self.entries(base); self.export(entries)
        return base,entries

    def upload(self,base, entries, local):
        known={x.oid for x in entries}; used=self.used_paths(base); todo=[]
        for h,f in local.items():
            if h in known or f.size>LIMIT or any(x.casefold() in f.path.name.casefold() for x in SENSITIVE): continue
            todo.append((f,choose_name(f.path.name,f.sha,used)))
        if not todo: out('没有符合要求的新增文件。'); return base,entries
        out(f'拟上传 {len(todo)} 个唯一文件，{sum(f.size for f,_ in todo)/MIB:.2f} MiB。')
        for i,(f,n) in enumerate(todo[:8],1): out(f'  [{i}/{len(todo)}] {n}  ({f.size/MIB:.2f} MiB)')
        if len(todo)>8: out(f'  其余 {len(todo)-8} 个文件见完整审核清单。')
        out(f'完整清单：{self.report}')
        if not confirm('已审核清单，确认有权分发且不含个人隐私，上传到 '+self.owner+'/'+self.repo+'？'):
            out('已取消上传。'); return base,entries
        self.identity()
        groups=[]; group=[]; total=0
        for item in todo:
            if group and total+item[0].size>BATCH:
                groups.append(group); group=[]; total=0
            group.append(item); total+=item[0].size
        if group: groups.append(group)
        completed=0
        for idx,group in enumerate(groups,1):
            out(f'上传批次 {idx}/{len(groups)}，共 {len(group)} 个文件')
            additions=[]; batch_rows=[]
            # Re-evaluate hashes after previous push/fetch (another device may have uploaded them).
            known={x.oid for x in entries}; used=self.used_paths(base)
            display=StageDisplay()
            try:
                for j,(f,planned) in enumerate(group,1):
                    if f.oid in known:
                        self.skipped_concurrent.append((f.path.name,f.size)); completed+=1
                        display.clear(); out(f'  跳过（云端已有）：{f.path.name}'); continue
                    name=choose_name(f.path.name,f.sha,used)
                    if file_stamp(f.path)!=f.stamp: raise RuntimeError(f'源文件已经改变：{f.path}；重新运行扫描。')
                    if name!=f.path.name: display.clear(); out(f'云端文件名：{name}')
                    prep_total=lambda: f'总准备 {BatchProgress.bar((j-1)*100/len(group))} {(j-1)*100/len(group):5.1f}% {j-1}/{len(group)} | 上传已确认或跳过 {completed}/{len(todo)}'
                    display.show(f'当前 [写入本地Git] {f.size/MIB:.2f}MiB | {f.path.name}',prep_total(),force=display.tty)
                    with f.path.open('rb') as stream:
                        oid=text(self.git('hash-object','-w','--stdin','--no-filters',infile=stream))
                    h,lfs=self.blob_digest(oid,f.size,progress=lambda n: display.show(local_line('本地校验',f.path.name,n,f.size),prep_total()),force=True)
                    if lfs or oid!=f.oid or h!=f.sha or file_stamp(f.path)!=f.stamp: raise RuntimeError(f'写入 Git 后校验失败：{f.path}')
                    additions.append((name,oid)); batch_rows.append((name,f.size)); known.add(f.oid)
                display.show(f'当前：本批准备完成（{len(additions)} 个待提交）',f'总准备 {BatchProgress.bar(100)} 100.0% {len(group)}/{len(group)} | 上传已确认或跳过 {completed}/{len(todo)}',final=True)
            finally: display.clear()
            if not additions: continue
            out(f'正在提交 (Commit)：{len(additions)} 个新增文件')
            commit=self.commit_additions(base,additions)
            out(f'提交成功：{commit[:12]}；开始推送。')
            out('下列文件已进入本批 Git 提交，正在整体传输（Git 百分比为对象包进度，不是单本书进度）：')
            for name,size in batch_rows[:8]: out(f'    {name} ({size/MIB:.2f} MiB)')
            if len(batch_rows)>8: out(f'    其余 {len(batch_rows)-8} 个文件见审核清单。')
            base=self.push_pending(commit,overall=(completed,len(todo),len(batch_rows)))
            self.uploaded.extend(batch_rows); completed+=len(batch_rows)
            out(f'本批已确认上传：{len(batch_rows)} 个文件，{sum(size for _,size in batch_rows)/MIB:.2f} MiB')
            StageDisplay().show('当前：本批上传已通过远端确认',upload_total((completed,len(todo),0)),final=True)
            entries=self.entries(base,quiet=True); self.export(entries)
        return base,entries

    def save_failed(self):
        report=self.csv.with_name(self.csv.stem+'_失败清单.csv')
        rows=[{'action':a,'path':p,'error':err} for a,p,err in self.failed]
        rows.extend({'action':'SCAN','path':p,'error':err} for p,err in self.scan_failed)
        rows.extend({'action':'SKIP_LFS','path':p,'error':'LFS 指针，不是书籍正文'} for p in self.lfs_skipped)
        if rows:
            write_csv(report,['action','path','error'],rows)
            out(f'失败/跳过清单：{report}（{len(rows)} 条；下次运行可重试失败项）')
        else:
            remove_stale_report(report)

    def download(self,entries,local):
        seen=set(local); todo=[]
        for e in entries:
            if e.oid not in seen: todo.append(e); seen.add(e.oid)
        if not todo: out('本地已拥有全部可处理的云端文件。'); return
        out(f'拟补齐 {len(todo)} 个唯一文件；目标：{self.dest}；HTTP 并发 {WORKERS}。')
        for i,e in enumerate(todo[:8],1): out(f'  [{i}/{len(todo)}] {e.path}')
        if len(todo)>8: out(f'  其余 {len(todo)-8} 个文件见审核清单：{self.report}')
        if not confirm('仅复制缺失内容，不覆盖任何文件，确认下载？'):
            out('已取消拉取。'); return
        self.dest.mkdir(parents=True,exist_ok=True)
        used={name_key(p.name) for p in self.dest.iterdir()}
        jobs=self.parallel_objects(todo)
        try:
            for e,size,error in jobs:
                if error:
                    self.failed.append(('DOWNLOAD',e.path,error)); out(f'  失败（继续其他文件）：{e.path}：{error}')
                    self.save_failed(); continue
                tmp=None
                try:
                    if shutil.disk_usage(self.dest).free<size+MIB: raise OSError('下载目录剩余空间不足')
                    name=choose_name(e.path,e.sha or e.oid,used); target=self.dest/name
                    fd,name_tmp=tempfile.mkstemp(prefix='.library-download-',suffix='.part',dir=self.dest); tmp=Path(name_tmp)
                    with os.fdopen(fd,'wb') as f: h,lfs=self.blob_digest(e.oid,size,f)
                    if lfs: self.lfs_skipped.append(e.path); out('跳过 Git LFS 指针：'+e.path); continue
                    if e.sha and h!=e.sha: raise GitError('下载 SHA-256 不匹配')
                    try: os.link(tmp,target)
                    except FileExistsError: raise
                    except OSError:
                        with target.open('xb') as dest:
                            try:
                                with tmp.open('rb') as src: shutil.copyfileobj(src,dest,4*MIB)
                            except BaseException:
                                dest.close(); target.unlink(missing_ok=True); raise
                    self.local[str(target.resolve())]=[file_stamp(target),h,e.oid,False]
                    self.downloaded.append((str(target),size)); self.save()
                except (OSError,RuntimeError,ValueError) as exc:
                    self.failed.append(('DOWNLOAD',e.path,str(exc))); out(f'  保存失败（继续）：{e.path}：{exc}'); self.save_failed()
                finally:
                    if tmp is not None: tmp.unlink(missing_ok=True)
        finally: jobs.close(); self.save(); self.save_failed()

    def make_plan(self,entries,local,candidates,oversize,sensitive,base):
        known={x.oid for x in entries}; used=self.used_paths(base); rows=[]; uploads=0; downloads=0
        for h,f in candidates.items():
            if h not in known and f.size<=LIMIT and not any(x.casefold() in f.path.name.casefold() for x in SENSITIVE):
                rows.append({'action':'UPLOAD','sha256':f.sha,'local_path':str(f.path),'remote_path':choose_name(f.path.name,f.sha,used),'size':f.size}); uploads+=1
        seen=set(local)
        for e in entries:
            if e.oid not in seen:
                rows.append({'action':'DOWNLOAD','sha256':e.sha,'local_path':str(self.dest),'remote_path':e.path,'size':e.size}); seen.add(e.oid); downloads+=1
        for p in oversize: rows.append({'action':'SKIP_OVER_100_MIB','local_path':str(p)})
        for p in sensitive: rows.append({'action':'SKIP_POSSIBLE_PRIVATE','local_path':str(p)})
        write_csv(self.report,['action','sha256','local_path','remote_path','size'],rows)
        out(f'云端 {len(entries)} 个文件；本地 {len(local)} 个已计算指纹的唯一文件；可上传 {uploads}；可下载 {downloads}；超限副本 {len(oversize)}；疑似隐私副本 {len(sensitive)}。')
        out(f'审核清单：{self.report}')

    def run(self,mode):
        base=self.fetch(); entries=self.entries(base)
        local,candidates,over,sensitive,count=self.scan(entries)
        self.save(); entries=self.entries(base)
        if self.scan_failed:
            self.save_failed()
            if mode in ('1','2','3'): raise RuntimeError('本地扫描不完整，已停止写入操作；请先处理失败清单。')
        if mode=='5':
            unknown={e.oid:e for e in entries if not e.sha}
            if unknown and confirm(f'还有 {len(unknown)} 个文件无 SHA-256，是否按需下载这些缺失对象以导出完整 CSV / JSON？',False):
                jobs=self.parallel_objects(list(unknown.values()))
                try:
                    for i,(e,size,error) in enumerate(jobs,1):
                        try:
                            if error: raise GitError(error)
                            self.blob_digest(e.oid,size); self.save()
                        except (OSError,RuntimeError,ValueError) as exc:
                            self.failed.append(('HASH',e.path,str(exc))); out(f'指纹补全失败（继续）：{e.path}：{exc}')
                finally: jobs.close(); self.save_failed()
                entries=self.entries(base)
            self.export(entries); self.save_failed(); return
        base,entries=self.resume(base,entries,mode in ('1','3'))
        self.make_plan(entries,local,candidates,over,sensitive,base)
        self.export(entries)
        if mode in ('1','3'): base,entries=self.upload(base,entries,candidates)
        if mode in ('2','3'):
            self.download(entries,local)
            entries=self.entries(base); self.export(entries)
        self.save_failed()
        out('本轮处理结束（有失败项，请查看清单并重试）。' if self.failed else '本轮处理完成。原书库未删除、未覆盖；CSV / JSON 只含真实 SHA-256 已核验的云端文件。')


def section(title):
    out('\n' + '=' * 62)
    out(title)
    out('=' * 62)


def menu_choice(label, choices, default=None):
    while True:
        s=input(label + (f' [{default}]' if default is not None else '') + ': ').strip()
        s=s or default
        if s in choices: return s
        out('无效选项，请输入 '+ ' / '.join(choices) +'。')


def yes_no(label, default=False):
    while True:
        s=input(label + (' [Y/n，回车=是]: ' if default else ' [y/N，回车=否]: ')).strip().lower()
        if not s: return default
        if s in ('y','yes','是'): return True
        if s in ('n','no','否'): return False
        out('请输入 Y（是）或 N（否）。')


def valid_dir(label, default='', allow_new=False):
    while True:
        value=prompt(label,default)
        if not value:
            out('请输入目录路径，例如 C:\\Books 或 ~/Documents/Books。'); continue
        p=path_input(value)
        if p.is_dir() or (allow_new and not p.exists()): return p
        out(f'不是有效文件夹：{p}。请重新输入。')


def show_connection(cfg):
    _,owner,repo=remote_info(cfg['remote'])
    out(f'远程仓库：{owner}/{repo}  |  分支：{cfg["branch"]}')
    out('本地书库：')
    for i,root in enumerate(cfg['sources'],1):
        p=path_input(root)
        out(f'  {i}. {p}' + ('' if p.is_dir() else ' [目录不可用]'))
    out(f'下载位置：{cfg["download"]}')
    out(f'链接清单（CSV）：{cfg["csv"]}')
    out(f'链接清单（JSON）：{Path(cfg["csv"]).with_suffix(".json")}')
    out(f'Git 缓存：{cfg["cache"]}')
    # Read local refs without contacting GitHub; never imply a cached value is current.
    cache=path_input(cfg['cache'])
    if not cache.is_dir():
        out('状态：尚未建立本地 Git 缓存，首次操作将自动建立轻量缓存。')
    elif shutil.which('git'):
        def ref_exists(ref):
            p=subprocess.run(['git','-C',str(cache),'rev-parse','--verify',ref],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            return p.returncode==0
        pending=ref_exists('refs/library-sync/pending/'+cfg['branch'])
        cached=ref_exists('refs/library-sync/trusted/'+cfg['branch'])
        out('状态：'+('存在待推送提交，下次上传/同步时可恢复。' if pending else ('已有本地缓存；云端最新状态尚未检查。' if cached else '尚未检查云端状态。')))


# V4.0: repository settings and machine-local directory preferences are independent.
# Old profile files are read only for one-time migration. Git caches are reused.
REPO_FIELDS = ('remote', 'branch', 'cache', 'seed')


def repo_key(url):
    # Keep protocol-specific caches distinct; case-insensitive GitHub names are
    # resolved to the previously saved URL when using owner/repo shorthand.
    return remote_info(url)[0]


def load_settings():
    path = HOME / 'settings_v50.json'
    if not path.exists() and (HOME/'settings_v40.json').exists():
        path=HOME/'settings_v40.json'
        out('已读取本机 V4 配置；复用缓存和目录。')
    if not path.exists() and (HOME/'settings_v35.json').exists():
        path=HOME/'settings_v35.json'
        out('已读取本机 V3.5 配置；继续复用原缓存及路径。')
    if path.exists():
        settings = load_json(path, None)
        if not isinstance(settings, dict) or not isinstance(settings.get('repositories'), dict) or not isinstance(settings.get('local'), dict):
            raise ValueError(f'同步配置无法读取：{path}。请先备份并检查，不会覆盖旧配置。')
        return settings
    settings = {'repositories': {}, 'local': {'sources': [], 'download': '', 'csv_by_repo': {}}, 'last_remote': ''}
    old = load_json(HOME / 'profiles.json', {})
    active = load_json(HOME / 'active.json', {})
    if not isinstance(old, dict): old = {}
    if not isinstance(active, dict): active = {}
    last = active.get('name')
    ordered = [k for k in old if k != last] + ([last] if last in old else [])
    for key in ordered:
        row = old[key]
        if not isinstance(row, dict): continue
        try:
            url = repo_key(row['remote'])
            settings['repositories'][url] = {k: row[k] for k in REPO_FIELDS if k in row}
            if row.get('csv'): settings['local']['csv_by_repo'][url] = row['csv']
            if isinstance(row.get('sources'), list) and row['sources']:
                settings['local']['sources'] = list(row['sources'])
                settings['local']['download'] = row.get('download', '')
            settings['last_remote'] = url
        except (KeyError, ValueError, TypeError): continue
    if settings['last_remote']:
        out('已读取本机旧版配置：复用已保存的仓库和缓存；本地书库路径现在独立选择。')
    return settings


def save_settings(settings, cfg):
    url = cfg['remote']
    settings['repositories'][url] = {k: cfg[k] for k in REPO_FIELDS}
    settings['last_remote'] = url
    local = settings['local']
    local['sources'] = list(cfg['sources'])
    local['download'] = cfg['download']
    local.setdefault('csv_by_repo', {})[url] = cfg['csv']
    atomic_json(HOME / 'settings_v50.json', settings)


def choose_remote(settings):
    section('第 1 步 / 3 · 选择 GitHub 仓库')
    out('输入仓库网页地址、SSH 地址或 用户名/仓库名。')
    out('回车使用括号中的仓库；选择仓库不会绑定本地书库目录。')
    default = settings.get('last_remote') or DEFAULT_REMOTE
    while True:
        try:
            raw = prompt('GitHub 仓库地址', default)
            url, owner, repo = remote_info(raw)
            if not raw.startswith(('https://', 'git@', 'ssh://')):
                matches = [k for k in settings['repositories'] if tuple(x.casefold() for x in remote_info(k)[1:]) == (owner.casefold(), repo.casefold())]
                if default in matches: url = default
                elif url not in matches and len(matches) == 1: url = matches[0]
            saved = settings['repositories'].get(url)
            if saved:
                out('已找到此仓库的本机记录，继续复用 Git 缓存。')
                return dict(saved)
            label = re.sub(r'[^A-Za-z0-9_.-]', '_', owner+'_'+repo)
            suffix = hashlib.sha256(url.encode('utf-8')).hexdigest()[:12]
            out('新仓库连接；首次只获取提交和目录树，不下载已有书籍正文。')
            return {'remote': url, 'branch': 'main', 'cache': str(HOME/'cache'/(label+'_'+suffix)), 'seed': ''}
        except ValueError as e: out(str(e))


def choose_sources(local):
    section('第 2 步 / 3 · 选择本机书库目录（与仓库独立）')
    out('填写原始电子书所在文件夹，支持多个目录，自动扫描子目录。')
    old = list(local.get('sources') or [])
    if old:
        out('上次在本机使用的目录：')
        for i, root in enumerate(old, 1):
            out(f'  {i}. {root}' + ('' if path_input(root).is_dir() else ' [当前不可用]'))
        out('[1] 使用上次目录  [2] 重新选择全部目录  [3] 添加目录  [4] 删除部分目录（仅取消扫描，不删除文件）')
        while True:
            action = menu_choice('选择本地目录（回车=使用上次）', ('1','2','3','4'), '1')
            if action == '2':
                old = []; break
            if action == '4':
                raw = input('输入要移除的序号（多个用空格分隔，回车取消）: ').strip()
                if not raw: continue
                try:
                    nums = {int(x) for x in raw.split()}
                    if not nums or min(nums)<1 or max(nums)>len(old): raise ValueError()
                except ValueError:
                    out('序号无效，请重新选择。'); continue
                old = [p for i,p in enumerate(old,1) if i not in nums]
            if any(not path_input(p).is_dir() for p in old):
                out('所选目录有不可用路径，请连接磁盘，或重新选择/移除该目录。')
                continue
            if action in ('1','4') and old: return list(dict.fromkeys(str(path_input(p)) for p in old))
            break
    else:
        out('本机还没有书库路径记录，请输入实际路径。Windows 和 macOS 可使用不同目录。')
    sources = list(dict.fromkeys(str(path_input(p)) for p in old))
    if not sources: sources.append(str(valid_dir('第一个本地书库目录')))
    while True:
        raw = input('添加另一个书库目录（回车结束）: ').strip()
        if not raw: break
        p = path_input(raw)
        if not p.is_dir(): out(f'目录不存在：{p}'); continue
        if str(p) in sources: out('该目录已经添加。'); continue
        sources.append(str(p))
    return sources


def choose_local(repo, local):
    sources = choose_sources(local)
    section('第 3 步 / 3 · 下载位置与链接清单')
    old_sources = [str(path_input(p)) for p in local.get('sources', [])]
    old_dest = local.get('download', '')
    # When source selection changes, suggest the newly selected first directory
    # rather than silently pulling files into a previous library.
    default_dest = old_dest if sources == old_sources and old_dest and path_input(old_dest).is_dir() else sources[0]
    out('拉取缺失文件时写入下载目录；不会覆盖原文件。')
    dest = valid_dir('下载保存目录（回车使用括号中的路径）', default_dest, True)
    _,_,repo_name = remote_info(repo['remote'])
    csv_default = local.get('csv_by_repo', {}).get(repo['remote']) or str(Path(sources[0]).parent/(repo_name+'_下载链接.csv'))
    out('CSV 和同名 JSON 均可导入藏书室。重复导出覆盖同名清单；不同仓库的路径可分别保存。')
    while True:
        csv_path = path_input(prompt('CSV 保存路径（回车使用默认）', csv_default))
        if csv_path.suffix.lower()=='.csv' and not csv_path.is_dir(): break
        out('请输入完整的 .csv 文件路径。')
    return dict(repo, sources=sources, download=str(dest), csv=str(csv_path))


def advanced(cfg):
    cfg = dict(cfg)
    section('高级设置（可选）')
    out('分支、Git 缓存及旧仓库复用属于仓库设置，不影响本地书库选择。')
    cfg['branch'] = prompt('Git 分支名称', cfg['branch'])
    out('缓存由程序管理，不是实际书库。复用当前缓存可避免重复下载。')
    cfg['cache'] = str(path_input(prompt('Git 缓存目录', cfg['cache'])))
    if not Path(cfg['cache']).exists():
        out('如已有普通 Git 仓库，可指定其路径以复用文件对象；没有则回车。')
        seed = prompt('已有 Git 工作仓库路径（可选）', cfg.get('seed',''))
        cfg['seed'] = str(path_input(seed)) if seed else ''
    return cfg


def validate_config(cfg):
    s = Store(cfg)
    if not s.roots or any(not p.is_dir() for p in s.roots):
        raise ValueError('至少选择一个有效的本机书库目录。')
    if subprocess.run(['git','check-ref-format',s.ref],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode:
        raise ValueError('Git 分支名无效。')
    for p in s.roots+[s.dest]:
        if overlaps(p,s.cache) or overlaps(p,s.state): raise ValueError('书库与 Git 缓存目录不能重叠：'+str(p))
    if any(overlaps(s.csv,p) for p in (s.cache,s.state)): raise ValueError('CSV 不能保存在 Git 缓存中。')
    seed = cfg.get('seed','')
    if seed and not s.cache.exists():
        old_repo=path_input(seed)
        if not old_repo.is_dir(): raise ValueError('旧 Git 仓库目录不可用，请修改高级设置。')
        if overlaps(old_repo,s.cache) or any(overlaps(old_repo,r) for r in s.roots+[s.dest]): raise ValueError('旧 Git 仓库不能与实际书库或缓存重叠。')
    # A previous source may have produced pending Git commits. They are tied
    # to the repository, not to the selected directory; never discard them.
    return cfg


def configure_session(settings, repo=None, local=None, offer_advanced=False):
    repo = choose_remote(settings) if repo is None else {k:repo[k] for k in REPO_FIELDS}
    cfg = choose_local(repo, settings['local'] if local is None else local)
    if offer_advanced and yes_no('需要高级设置（分支、缓存路径、复用旧 Git 仓库）？',False):
        cfg = advanced(cfg)
    validate_config(cfg)
    section('确认本次工作区')
    show_connection(cfg)
    out('仓库与本地目录独立保存；下次可分别修改。')
    if not yes_no('保存以上设置并继续？',True): return None
    save_settings(settings,cfg)
    return cfg


def stop_process(p):
    if p.poll() is not None:
        if os.name!='nt':
            try: os.killpg(p.pid,signal.SIGTERM)
            except OSError: pass
        return
    try:
        if os.name=='nt':
            subprocess.run(['taskkill','/PID',str(p.pid),'/T','/F'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=8)
        else: os.killpg(p.pid,signal.SIGTERM)
        p.wait(timeout=4)
    except (OSError,subprocess.TimeoutExpired):
        try:
            if os.name=='nt': p.kill()
            else: os.killpg(p.pid,signal.SIGKILL)
        except OSError: pass
        p.wait(timeout=5)


def pid_alive(pid):
    if pid<=0: return None
    if os.name=='nt':
        import ctypes
        k=ctypes.WinDLL('kernel32',use_last_error=True)
        k.OpenProcess.argtypes=[ctypes.c_ulong,ctypes.c_int,ctypes.c_ulong]; k.OpenProcess.restype=ctypes.c_void_p
        k.CloseHandle.argtypes=[ctypes.c_void_p]
        h=k.OpenProcess(0x100000,0,pid)
        if not h: return False if ctypes.get_last_error()==87 else None
        try:
            k.WaitForSingleObject.argtypes=[ctypes.c_void_p,ctypes.c_ulong]
            r=k.WaitForSingleObject(h,0); return True if r==258 else False if r==0 else None
        finally: k.CloseHandle(h)
    try: os.kill(pid,0); return True
    except ProcessLookupError: return False
    except PermissionError: return True
    except OSError: return None


@contextmanager
def operation_lock(state):
    state.mkdir(parents=True,exist_ok=True)
    # Persistent advisory guard is automatically released by the OS on crash.
    # Also honor the older version's running.lock to prevent cross-version races.
    with (state/'v5.guard').open('a+b') as guard:
        guard.seek(0,os.SEEK_END)
        if guard.tell()==0: guard.write(b'0'); guard.flush()
        guard.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(guard.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(guard.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError: raise RuntimeError('已有 V5 任务正在使用本缓存，请先退出另一进程。')
        lock=state/'running.lock'; owned=False
        try:
            for _ in range(2):
                try:
                    fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
                    owned=True
                    with os.fdopen(fd,'w') as f: f.write(str(os.getpid())); f.flush()
                    break
                except FileExistsError:
                    try: pid=int(lock.read_text().strip())
                    except (ValueError,OSError): pid=0
                    if pid_alive(pid) is not False:
                        raise RuntimeError(f'旧版任务可能仍在运行（PID {pid}）；确认退出后才能处理锁：{lock}')
                    out(f'已发现旧版遗留锁（PID {pid} 不存在），自动清理。'); lock.unlink()
            if not owned: raise RuntimeError('无法安全获取运行锁')
            yield
        finally:
            if owned: lock.unlink(missing_ok=True)
            if os.name=='nt':
                guard.seek(0); msvcrt.locking(guard.fileno(),msvcrt.LK_UNLCK,1)
            else: fcntl.flock(guard.fileno(),fcntl.LOCK_UN)


def run_operation(cfg,mode,refresh=False):
    state=Store(cfg,refresh).state
    with operation_lock(state):
        store=Store(cfg,refresh)
        try:
            store.init(); store.run(mode)
        finally:
            if mode in ('1','2','3'):
                section('本轮已确认操作清单（即使中断也会显示已完成部分）')
                transfer_summary('已确认上传',store.uploaded)
                transfer_summary('已拉取至本地书库',store.downloaded)
                if store.skipped_concurrent: transfer_summary('其他设备已上传，跳过',store.skipped_concurrent)
                out(f'失败：{len(store.failed)}；LFS 跳过：{len(store.lfs_skipped)}；尚未确认的提交不计为上传成功。')
            if store.failed or store.scan_failed or store.lfs_skipped: store.save_failed()

def main():
    if sys.version_info<(3,9): raise RuntimeError('需要 Python 3.9 或更新版本')
    if not shutil.which('git'):
        raise RuntimeError('未找到 Git。安装 Git 后重启 PyCharm；macOS 可执行 xcode-select --install。')
    if subprocess.run(['git','--no-lazy-fetch','--version'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode:
        raise RuntimeError('当前 Git 不支持 --no-lazy-fetch。请更新 Git（macOS: brew install git），确保 PyCharm 使用新版 Git，再运行。')
    section('藏书室 · Git 同步助手 V5.0.6 · 全流程统一进度')
    out('提交并推送：上传本地新增文件。拉取：补齐云端独有文件。')
    out('同步：先上传再拉取。只增不删，不覆盖原书，不强制推送。')
    out('每次启动分别选择仓库和本机书库。默认路径只来自本机记录。')
    out('轻量模式：以 Git Blob 指纹比对内容；SHA-256 用于藏书室。')
    out('上传/差异分析不下载远端书籍正文；拉取或主动补全指纹才按需下载。')
    out('下载优先 4 路 HTTP，失败才使用有超时的单对象 Git；失败清单可重试。')
    out('扫描、上传准备、Git Fetch、Push 和下载统一双行进度；Git 对象比例不等于文件字节比例。')
    out('链接清单自动同时导出 CSV 和 JSON；固定文件名覆盖，不新增历史备份；原完整清单不会被不完整结果覆盖。')
    HOME.mkdir(parents=True,exist_ok=True)
    settings = load_settings()
    while True:
        try:
            cfg = configure_session(settings, offer_advanced=True)
            if cfg is None: out('已取消设置。'); return
            break
        except (ValueError,OSError) as e:
            out('设置未保存：'+str(e))
            if not yes_no('重新选择工作区？',True): return
    while True:
        section('当前仓库与本机工作区')
        show_connection(cfg)
        out('\n[1] 提交并推送 (Commit & Push)  本地新增 → GitHub【默认】')
        out('[2] 拉取 (Pull)                GitHub 独有文件 → 本地')
        out('[3] 同步 (Sync)                先推送，再拉取，双方补齐')
        out('[4] 查看差异 (Status)          只检查，不修改书库或远端')
        out('[5] 导出下载链接               生成藏书室 CSV / JSON')
        out('[6] 更换本地书库目录           保持当前 GitHub 仓库及缓存')
        out('[7] 切换 GitHub 仓库           独立选择本机目录')
        out('[8] 高级设置                   分支、缓存、复用旧仓库')
        out('[0] 退出')
        mode=menu_choice('请选择操作（回车=提交并推送）',('1','2','3','4','5','6','7','8','0'),'1')
        if mode=='0': out('已退出。'); return
        if mode in ('6','7','8'):
            try:
                if mode=='6': updated=configure_session(settings,repo=cfg)
                elif mode=='7': updated=configure_session(settings,offer_advanced=True)
                else:
                    updated=validate_config(advanced(cfg))
                    section('确认高级设置'); show_connection(updated)
                    if yes_no('保存以上设置？',True): save_settings(settings,updated)
                    else: updated=None
                if updated: cfg=updated
                else: out('已取消修改，继续使用原工作区。')
            except (ValueError,OSError) as e: out('设置未保存：'+str(e))
            continue
        labels={'1':'提交并推送','2':'拉取','3':'同步','4':'查看差异','5':'导出下载链接'}
        section(labels[mode])
        out('首先读取 GitHub 最新状态（Fetch），再执行所选操作。')
        out('轻量 Fetch：只获取提交与目录树；上传不会自动下载旧书正文。')
        if mode=='4': out('本模式不推送、不复制书籍；会更新缓存并生成差异和链接清单。')
        try:
            run_operation(cfg,mode)
            out('\n操作结束。')
        except KeyboardInterrupt:
            out('\n操作已中止，待推送提交保留。')
        except Exception as e:
            out('\n操作未完成：'+str(e))
            out('可以检查网络、目录或 Git 登录后，在菜单中重新操作。')
        input('\n按 Enter 返回主菜单...')

if __name__=='__main__':
    try: main()
    except (KeyboardInterrupt,EOFError):
        out('\n已停止。云端数据未被强制覆盖；如有待上传提交，下次自动检查。'); sys.exit(130)
    except Exception as e:
        print('\n停止：'+str(e),file=sys.stderr); sys.exit(1)
