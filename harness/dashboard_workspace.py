"""Bounded, read-only dashboard views of workspace and recorded task evidence."""
from __future__ import annotations
import hashlib,json,stat
from pathlib import Path
from .tools import safe_path, ArgError
from .coding import iter_files
from .secure_fs import read_bytes as bounded_read


def list_workspace(root):
    root=Path(root).resolve();out=[]
    for p in iter_files(root,limit=1500):
        try:
            st=p.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1:continue
            out.append({'path':p.relative_to(root).as_posix(),'bytes':st.st_size})
        except OSError:continue
    return {'files':sorted(out,key=lambda x:x['path']),'limit':1500}


def read_workspace(root,path):
    root=Path(root).resolve();p=safe_path(root,path);st=p.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_size>2_000_000:raise ValueError('not an ordinary bounded workspace file')
    data=bounded_read(root,p,2_000_000)
    if b'\x00' in data[:4096]:raise ValueError('binary file; text preview unavailable')
    return {'path':p.relative_to(root).as_posix(),'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest(),'text':data.decode('utf-8',errors='replace')}


def read_artifact(store,workspace,aid):
    row=store.artifact(aid)
    if row is None:raise ValueError('artifact not found')
    p=Path(row['path']).absolute();roots=[Path(workspace).resolve(),(store.dir/'artifacts').resolve()]
    if not any(root in p.parents for root in roots):raise ValueError('artifact outside approved roots')
    st=p.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_size>2_000_000:raise ValueError('artifact is not a bounded regular file')
    data=bounded_read(next(root for root in roots if root in p.parents),p,2_000_000)
    if hashlib.sha256(data).hexdigest()!=row['sha']:raise ValueError('artifact was changed after recording')
    if b'\x00' in data[:4096]:raise ValueError('binary artifact; text preview unavailable')
    return {'id':aid,'kind':row['kind'],'text':data.decode('utf-8',errors='replace'),'sha256':row['sha']}
