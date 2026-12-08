# -*- coding: utf-8 -*-
"""Cross-platform additive GitHub library sync. Python 3.9+, Git; no pip packages."""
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
import unicodedata
from dataclasses import dataclass
from urllib.parse import quote

MIB = 1024 ** 2
LIMIT = 100 * MIB
BATCH = 400 * MIB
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

def confirm(label):
    return input(label + '（输入 Y 确认）: ').strip().upper() == 'Y'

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

def hash_stream(f, target=None):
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
    return h.hexdigest(), total, first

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
    size: int
    sha: str

@dataclass(frozen=True)
class Local:
    path: Path
    sha: str
    size: int
    stamp: list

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
        self.backed_up=False
        self.env=os.environ.copy()
        # Avoid inherited IDE Git index/worktree overrides.
        for key in ('GIT_DIR','GIT_WORK_TREE','GIT_INDEX_FILE','GIT_COMMON_DIR','GIT_OBJECT_DIRECTORY','GIT_ALTERNATE_OBJECT_DIRECTORIES','GIT_NAMESPACE'):
            self.env.pop(key,None)

    def call(self,*args, data=None, infile=None, extra=None, check=True):
        env=self.env.copy(); env.update(extra or {})
        p=subprocess.run(['git','-C',str(self.cache),*args],input=data,stdin=infile,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env)
        if check and p.returncode:
            raise GitError(f'Git {args[0]} 失败: {text(p.stderr) or text(p.stdout)}')
        return p

    def git(self,*args,**kw):
        return self.call(*args,**kw).stdout

    def network(self,*args):
        for i in range(1,6):
            out(f'Git {args[0]}（尝试 {i}/5）')
            p=subprocess.Popen(['git','-C',str(self.cache),*args],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,env=self.env)
            chunks=[]
            try:
                # Git progress frequently uses carriage returns; show it while running.
                for line in iter(p.stdout.readline,b''):
                    chunks.append(line); print(line.decode('utf-8','replace'),end='',flush=True)
                rc=p.wait()
            except BaseException:
                p.terminate(); p.wait(); raise
            finally:
                p.stdout.close()
            if rc==0: return
            log=b''.join(chunks).decode('utf-8','replace')
            if i==5 or PERMANENT.search(log) or not TRANSIENT.search(log):
                raise GitError('网络/Git 操作失败；已创建的待推送提交保留，不强制覆盖远端。')
            out('临时网络异常，30 秒后重试。'); time.sleep(30)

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

    def fetch(self):
        # Exact branch only; no checkout, no force push. A non-fast-forward remote
        # update is detected by comparing with the previous fetched commit.
        previous=self.rev(self.remote_ref)
        # Fetch into a disposable ref first; never overwrite our last trusted ref.
        fetched='refs/library-sync/fetched/'+self.branch
        self.network('fetch','--no-tags','--progress','origin','+'+self.ref+':'+fetched)
        current=self.rev(fetched)
        if not current: raise RuntimeError('远端分支不存在；请先在 GitHub 初始化该分支（例如添加 README）。')
        if previous and not self.ancestor(previous,current):
            raise RuntimeError('远端历史发生重写；为安全起见已停止。请核实仓库后使用新的独立缓存。')
        self.git('update-ref',self.remote_ref,current,previous or ('0'*len(current)))
        return current

    def blob_digest(self,oid,size,target=None):
        old=self.blobs.get(oid)
        if target is None and isinstance(old,list) and len(old)==3 and old[0]==size and re.fullmatch(r'[0-9a-f]{64}',str(old[1])) and isinstance(old[2],bool):
            return old[1],old[2]
        p=subprocess.Popen(['git','-C',str(self.cache),'cat-file','blob',oid],stdout=subprocess.PIPE,stderr=None,env=self.env)
        try:
            h,n,first=hash_stream(p.stdout,target)
            if p.wait()!=0 or n!=size:
                raise GitError('Git 文件对象读取失败或长度不一致')
        except BaseException:
            p.kill(); p.wait(); raise
        finally: p.stdout.close()
        lfs=(size<2048 and first.startswith(b'version https://git-lfs.github.com/spec/v1\n') and b'oid sha256:' in first)
        self.blobs[oid]=[size,h,lfs]
        return h,lfs

    def entries(self,commit,quiet=False):
        if not commit: return []
        rows=[]; skipped=[]
        for i,line in enumerate(self.git('ls-tree','-r','-l','-z',commit).split(b'\0')):
            if not line: continue
            meta, raw=line.split(b'\t',1)
            mode,typ,oid,size=meta.decode('ascii').split()
            if typ!='blob' or mode not in ('100644','100755'): continue
            try: path=raw.decode('utf-8')
            except UnicodeDecodeError:
                skipped.append('非 UTF-8 文件名'); continue
            if Path(path).suffix.lower() not in FORMATS: continue
            sha,lfs=self.blob_digest(oid,int(size))
            if lfs: skipped.append(path+' (LFS 指针)'); continue
            rows.append(Entry(path,oid,int(size),sha))
            if not quiet and len(rows)%100==0: out(f'云端文件指纹：{len(rows)}')
        if skipped and not quiet: out(f'跳过无法处理的云端文件 {len(skipped)} 个（LFS/非法编码，不生成错误链接）')
        return rows

    def local_hash(self,p):
        stamp=file_stamp(p); key=str(p.resolve()); old=self.local.get(key)
        if isinstance(old,list) and len(old)==2 and old[0]==stamp and re.fullmatch(r'[0-9a-f]{64}',str(old[1])):
            return old[1],stamp
        with p.open('rb') as f: h,n,_=hash_stream(f)
        if n!=stamp[0] or file_stamp(p)!=stamp: raise RuntimeError(f'文件读取期间发生变化: {p}')
        self.local[key]=[stamp,h]
        return h,stamp

    def scan(self, entries):
        remote_sizes={x.size for x in entries}
        files={}; candidates={}; blocked=set(); oversized=[]; sensitive=[]; seen_paths=set(); count=0
        roots=list(dict.fromkeys(self.roots+[self.dest]))
        for root in roots:
            if not root.is_dir():
                if root==self.dest and root not in self.roots: continue
                raise RuntimeError(f'书库目录不存在或未连接: {root}；请修改配置或连接磁盘。')
            out(f'扫描: {root}')
            for p in walk(root):
                canonical=p.resolve()
                if canonical in seen_paths: continue
                seen_paths.add(canonical)
                count+=1; size=p.stat().st_size
                if size>LIMIT:
                    oversized.append(p)
                    if size not in remote_sizes: continue
                h,stamp=self.local_hash(p)
                private=any(x.casefold() in p.name.casefold() for x in SENSITIVE)
                if private: sensitive.append(p); blocked.add(h)
                f=Local(p,h,size,stamp)
                files.setdefault(h,f)
                if root in self.roots and not private:
                    candidates.setdefault(h,f)
                if count%100==0: out(f'已扫描 {count} 个本地文件')
        return files,{h:f for h,f in candidates.items() if h not in blocked},oversized,sensitive,count

    def export(self, entries):
        if not self.backed_up and self.csv.exists():
            shutil.copy2(self.csv,self.csv.with_name(self.csv.name+'.bak'))
            self.backed_up=True
        branch=quote(self.branch,safe='') if '/' not in self.branch else 'refs/heads/'+quote(self.branch,safe='/')
        raw=f'https://raw.githubusercontent.com/{self.owner}/{self.repo}/{branch}/'
        write_csv(self.csv,FIELDS,({'sha256':e.sha,'filename':e.path.split('/')[-1],'provider':'GitHub','url':raw+quote(e.path,safe='/'),'password':'','path':e.path,'linkType':'direct'} for e in entries))
        out(f'已导出 {len(entries)} 条已确认云端文件链接：{self.csv}')
        self.save()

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
            tree=text(self.git('write-tree',extra=env))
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

    def push_pending(self,commit):
        self.network('push','--progress','origin',commit+':'+self.ref)
        # Confirm server state by fetching; if interrupted, pending ref survives.
        current=self.fetch()
        if not self.ancestor(commit,current): raise RuntimeError('未能确认远端包含本次提交，待提交引用保留。')
        self.git('update-ref','-d',self.pending_ref,commit)
        return current

    def resume(self,base, entries, allow):
        pending=self.rev(self.pending_ref)
        if not pending: return base,entries
        if self.ancestor(pending,base):
            self.git('update-ref','-d',self.pending_ref,pending)
            out('上次待推送提交已经在云端，已确认。'); return base,entries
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
        if self.ancestor(base,pending):
            base=self.push_pending(pending)
        else:
            # Another device advanced the branch: replay only additions, dedup by SHA.
            known={e.sha for e in entries}; used=self.used_paths(base); replay=[]
            for e in additions:
                if e.sha not in known:
                    replay.append((choose_name(e.path,e.sha,used),e.oid)); known.add(e.sha)
            if not replay:
                self.git('update-ref','-d',self.pending_ref,pending)
                out('待上传内容已由其他设备上传，全部跳过。')
                return base,entries
            self.git('update-ref','refs/library-sync/recovery/'+pending,pending)
            commit=self.commit_additions(base,replay,pending)
            base=self.push_pending(commit)
        entries=self.entries(base); self.export(entries)
        return base,entries

    def upload(self,base, entries, local):
        known={x.sha for x in entries}; used=self.used_paths(base); todo=[]
        for h,f in local.items():
            if h in known or f.size>LIMIT or any(x.casefold() in f.path.name.casefold() for x in SENSITIVE): continue
            todo.append((f,choose_name(f.path.name,h,used)))
        if not todo: out('没有符合要求的新增文件。'); return base,entries
        out(f'拟上传 {len(todo)} 个唯一文件，{sum(f.size for f,_ in todo)/MIB:.2f} MiB。')
        for f,n in todo[:30]: out(f'  {n}  ({f.size/MIB:.2f} MiB)')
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
        for idx,group in enumerate(groups,1):
            out(f'上传批次 {idx}/{len(groups)}，共 {len(group)} 个文件')
            additions=[]
            # Re-evaluate hashes after previous push/fetch (another device may have uploaded them).
            known={x.sha for x in entries}; used=self.used_paths(base)
            for f,planned in group:
                if f.sha in known: continue
                name=choose_name(f.path.name,f.sha,used)
                if file_stamp(f.path)!=f.stamp: raise RuntimeError(f'源文件已经改变：{f.path}；重新运行扫描。')
                with f.path.open('rb') as stream:
                    oid=text(self.git('hash-object','-w','--stdin','--no-filters',infile=stream))
                h,lfs=self.blob_digest(oid,f.size)
                if lfs or h!=f.sha or file_stamp(f.path)!=f.stamp: raise RuntimeError(f'写入 Git 后校验失败：{f.path}')
                additions.append((name,oid)); known.add(f.sha)
            if not additions: continue
            commit=self.commit_additions(base,additions)
            base=self.push_pending(commit)
            entries=self.entries(base,quiet=True); self.export(entries)
        return base,entries

    def download(self,entries,local):
        seen=set(local); todo=[]
        for e in entries:
            if e.sha not in seen: todo.append(e); seen.add(e.sha)
        if not todo: out('本地已拥有全部可处理的云端文件。'); return
        out(f'拟补齐 {len(todo)} 个唯一文件，{sum(e.size for e in todo)/MIB:.2f} MiB；目标：{self.dest}')
        if not confirm('仅复制缺失内容，不覆盖任何文件，确认下载？'): return
        self.dest.mkdir(parents=True,exist_ok=True)
        used={name_key(p.name) for p in self.dest.iterdir()}
        for i,e in enumerate(todo,1):
            name=choose_name(e.path,e.sha,used); target=self.dest/name
            fd,tmp=tempfile.mkstemp(prefix='.library-download-',suffix='.part',dir=self.dest)
            tmp=Path(tmp)
            try:
                with os.fdopen(fd,'wb') as f: h,lfs=self.blob_digest(e.oid,e.size,f)
                if lfs or h!=e.sha: raise RuntimeError('下载校验失败：'+e.path)
                try:
                    os.link(tmp,target)  # Atomic, fails if destination already exists.
                except FileExistsError: raise
                except OSError:
                    # FAT/cloud folders may not support hardlinks; exclusive create avoids overwrites.
                    with target.open('xb') as dest:
                        try:
                            with tmp.open('rb') as src: shutil.copyfileobj(src,dest,4*MIB)
                        except BaseException:
                            dest.close(); target.unlink(missing_ok=True); raise
                self.local[str(target.resolve())]=[file_stamp(target),e.sha]
                out(f'[{i}/{len(todo)}] 已补齐：{target.name}')
            finally: tmp.unlink(missing_ok=True)
        self.save()

    def make_plan(self,entries,local,candidates,oversize,sensitive,base):
        known={x.sha for x in entries}; used=self.used_paths(base); rows=[]; uploads=0; downloads=0
        for h,f in candidates.items():
            if h not in known and f.size<=LIMIT and not any(x.casefold() in f.path.name.casefold() for x in SENSITIVE):
                rows.append({'action':'UPLOAD','sha256':h,'local_path':str(f.path),'remote_path':choose_name(f.path.name,h,used),'size':f.size}); uploads+=1
        seen=set(local)
        for e in entries:
            if e.sha not in seen:
                rows.append({'action':'DOWNLOAD','sha256':e.sha,'local_path':str(self.dest),'remote_path':e.path,'size':e.size}); seen.add(e.sha); downloads+=1
        for p in oversize: rows.append({'action':'SKIP_OVER_100_MIB','local_path':str(p)})
        for p in sensitive: rows.append({'action':'SKIP_POSSIBLE_PRIVATE','local_path':str(p)})
        write_csv(self.report,['action','sha256','local_path','remote_path','size'],rows)
        out(f'云端 {len(entries)} 个文件；本地 {len(local)} 个已计算指纹的唯一文件；可上传 {uploads}；可下载 {downloads}；超限副本 {len(oversize)}；疑似隐私副本 {len(sensitive)}。')
        out(f'审核清单：{self.report}')

    def run(self,mode):
        base=self.fetch(); entries=self.entries(base)
        self.export(entries)
        if mode=='5': return
        base,entries=self.resume(base,entries,mode in ('1','3'))
        local,candidates,over,sensitive,count=self.scan(entries)
        self.save(); self.make_plan(entries,local,candidates,over,sensitive,base)
        if mode in ('1','3'): base,entries=self.upload(base,entries,candidates)
        if mode in ('2','3'): self.download(entries,local)
        out('本轮处理完成。原书库未删除、未覆盖；CSV 仅包含已确认的云端文件。')


def configure(old=None):
    old=old or {}
    url,owner,repo=remote_info(prompt('GitHub 仓库地址（HTTPS、SSH 或 owner/repo）',old.get('remote',DEFAULT_REMOTE)))
    branch=prompt('分支',old.get('branch','main'))
    # Cache name only, not user data or credentials.
    label=re.sub(r'[^A-Za-z0-9_.-]','_',owner+'_'+repo+'_'+branch)
    if not label or label in ('.','..'): raise ValueError('缓存名无效')
    cache=path_input(prompt('独立 Git 缓存目录（不要选旧的工作仓库）',old.get('cache',str(HOME/'cache'/label))))
    seed=old.get('seed','')
    if not cache.exists():
        out('若本机已有昨天的 Git 工作仓库，可填其路径以复用已有对象；没有直接回车。')
        seed=prompt('旧 Git 仓库路径（可选）',seed)
    out('逐个输入本地书库文件夹路径，每行一个；直接回车结束。路径可包含空格。')
    if old.get('sources'): out('现有来源：'+' | '.join(old['sources']))
    sources=[]
    while True:
        s=input('书库路径（空行结束）: ').strip()
        if not s: break
        p=path_input(s)
        if not p.is_dir(): out('此目录不存在，请核对。'); continue
        sources.append(str(p))
    if not sources: sources=old.get('sources',[])
    if not sources: raise ValueError('请至少填写一个存在的书库目录')
    dest=path_input(prompt('下载缺失文件到哪个目录',old.get('download',sources[0])))
    csv_path=path_input(prompt('下载链接 CSV 输出完整路径',old.get('csv',str(Path(sources[0]).parent/(repo+'_下载链接.csv')))))
    if csv_path.suffix.lower()!='.csv': raise ValueError('输出文件必须是 .csv')
    return {'remote':url,'branch':branch,'cache':str(cache),'seed':str(path_input(seed)) if seed else '', 'sources':list(dict.fromkeys(sources)),'download':str(dest),'csv':str(csv_path)}


def main():
    if sys.version_info<(3,9): raise RuntimeError('需要 Python 3.9 或更新版本')
    out('=== 藏书室 · GitHub 跨平台增量同步 ===')
    out('默认上传优先；只新增，不传播删除，不强制推送。')
    HOME.mkdir(parents=True,exist_ok=True)
    profile=HOME/'profiles.json'; profiles=load_json(profile,{})
    if not isinstance(profiles,dict): profiles={}
    if profiles:
        out('本机配置：'+', '.join(profiles))
    name=prompt('配置名称（新名称将建立独立配置）',next(iter(profiles),'default'))
    cfg=profiles.get(name)
    if not cfg or confirm('是否修改此配置？'):
        cfg=configure(cfg); profiles[name]=cfg; atomic_json(profile,profiles)
    out('\n1. 增量上传（默认）\n2. 下载云端独有文件\n3. 双向补齐（先上传再下载）\n4. 仅比较并导出差异清单\n5. 仅导出云端下载链接\n0. 退出')
    mode=prompt('选择操作','1')
    if mode=='0': return
    if mode not in ('1','2','3','4','5'): raise ValueError('无效选项')
    refresh=confirm('是否忽略已有 SHA-256 缓存并重新计算？')
    store=Store(cfg,refresh)
    store.init()
    # Exclusive local lock protects cache, index refs and output on a single machine.
    store.state.mkdir(parents=True,exist_ok=True)
    lock=store.state/'running.lock'
    try:
        fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
    except FileExistsError:
        raise RuntimeError(f'已有任务或上次异常退出：{lock}。确认没有脚本运行后，可手动删除此锁文件再试。')
    try:
        with os.fdopen(fd,'w') as f: f.write(str(os.getpid()))
        store.run(mode)
    finally: lock.unlink(missing_ok=True)

if __name__=='__main__':
    try: main()
    except (KeyboardInterrupt,EOFError):
        out('\n已停止。云端数据未被强制覆盖；如有待上传提交，下次自动检查。'); sys.exit(130)
    except Exception as e:
        print('\n停止：'+str(e),file=sys.stderr); sys.exit(1)
