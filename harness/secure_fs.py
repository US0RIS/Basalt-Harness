"""Bounded ordinary-file operations for the trusted host side of the runtime.

POSIX reads and replacements traverse directories using no-follow directory handles.
Windows checks the opened file's final pathname before reading; replacement uses a
same-directory temporary file and rechecks ancestry. This is defense in depth, not
isolation from a hostile concurrent host process (especially on Windows).
"""
from __future__ import annotations
import contextlib
import os
import stat
import tempfile
import uuid
from pathlib import Path

DEFAULT_MAX = 16_000_000


def _parts(root, path):
    # The operator's configured root may itself have a platform alias (macOS
    # /var -> /private/var). Normalize only that trusted root, never a
    # descendant: the no-follow directory walk must still reject links below it.
    supplied_root = Path(root).absolute()
    root = supplied_root.resolve(strict=True)
    p = Path(path)
    if p.is_absolute():
        for base in (supplied_root, root):
            try:
                parts = p.relative_to(base).parts
                break
            except ValueError:
                continue
        else:
            raise ValueError('path outside approved root')
    else:
        parts = p.parts
    if not parts or any(x in ('', '.', '..') or '\x00' in x or (os.name=='nt' and ':' in x) for x in parts):
        raise ValueError('invalid file path')
    return root,parts


def _ordinary(st, max_bytes):
    if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1:
        raise ValueError('not a regular singly-linked file')
    if st.st_size>max_bytes: raise ValueError('file exceeds read budget')


def _reparse(p):
    st=p.lstat()
    return p.is_symlink() or bool(getattr(st,'st_file_attributes',0)&0x400)


@contextlib.contextmanager
def _parent(root, parts, create=False):
    """Walk without following symlinks, retaining the parent handle."""
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            if create:
                try: os.mkdir(part,dir_fd=fd)
                except FileExistsError: pass
            child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            os.close(fd);fd=child
        yield fd,parts[-1]
    finally: os.close(fd)


def _win_path(root,parts,create=False):
    p=root
    for i,x in enumerate(parts):
        p=p/x
        if create and i<len(parts)-1:
            try:p.mkdir()
            except FileExistsError:pass
        if p.exists() or p.is_symlink():
            if _reparse(p):raise ValueError('reparse point is not permitted')
            if root not in p.resolve(strict=True).parents:raise ValueError('path escaped approved root')
    return p


def _win_verify_handle(fd,root,parts):
    import ctypes, msvcrt
    from ctypes import wintypes
    fn=ctypes.WinDLL('kernel32',use_last_error=True).GetFinalPathNameByHandleW
    fn.argtypes=[wintypes.HANDLE,wintypes.LPWSTR,wintypes.DWORD,wintypes.DWORD];fn.restype=wintypes.DWORD
    handle=msvcrt.get_osfhandle(fd); buf=ctypes.create_unicode_buffer(32768)
    n=fn(handle,buf,len(buf),0)
    if not n or n>=len(buf):raise OSError('cannot verify opened file path')
    actual=buf.value
    if actual.startswith('\\\\?\\UNC\\'):actual='\\\\'+actual[8:]
    elif actual.startswith('\\\\?\\'):actual=actual[4:]
    expected=root.joinpath(*parts)
    if os.path.normcase(os.path.normpath(actual))!=os.path.normcase(os.path.normpath(str(expected))):
        raise ValueError('opened file differs from authorized pathname')


def read_bytes(root,path,max_bytes=DEFAULT_MAX):
    root,parts=_parts(root,path)
    if os.name=='nt':
        p=_win_path(root,parts);_ordinary(p.lstat(),max_bytes)
        fd=os.open(p,os.O_RDONLY|os.O_BINARY)
    else:
        with _parent(root,parts) as (parent,name):
            # O_NONBLOCK prevents a raced FIFO from blocking before fstat.
            fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent)
    with os.fdopen(fd,'rb') as f:
        _ordinary(os.fstat(f.fileno()),max_bytes)
        if os.name=='nt':_win_verify_handle(f.fileno(),root,parts)
        data=f.read(max_bytes+1)
        if len(data)>max_bytes:raise ValueError('file grew beyond read budget')
        return data


def replace_bytes(root,path,data,*,expected=None,create=False,max_bytes=DEFAULT_MAX):
    """Atomic replace; optional optimistic precondition. Reject aliases and special files.

    expected is exact old bytes, create=True requires a missing destination. This does
    not synchronize independent hostile processes; callers serialize runtime writers.
    """
    if not isinstance(data,bytes) or len(data)>max_bytes:raise ValueError('write exceeds file budget')
    root,parts=_parts(root,path); target=root.joinpath(*parts)
    def check():
        try: current=read_bytes(root,target,max_bytes)
        except FileNotFoundError:current=None
        if create and current is not None:raise FileExistsError(str(target))
        if expected is not None and current!=expected:raise ValueError('file changed since inspection')
    if os.name=='nt':
        target=_win_path(root,parts,create=True);check()
        fd,tmp=tempfile.mkstemp(dir=target.parent,prefix='.basalt-')
        try:
            with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
            _win_path(root,parts);check()
            if create:os.rename(tmp,target) # Windows refuses to overwrite existing files
            else:os.replace(tmp,target)
        finally:
            try:os.unlink(tmp)
            except FileNotFoundError:pass
    else:
        with _parent(root,parts,create=True) as (parent,name):
            check(); tmp='.basalt-'+uuid.uuid4().hex
            try: mode=stat.S_IMODE(os.stat(name,dir_fd=parent,follow_symlinks=False).st_mode)&0o777
            except FileNotFoundError:mode=0o600
            fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=parent)
            try:
                with os.fdopen(fd,'wb') as f:
                    os.fchmod(f.fileno(),mode);f.write(data);f.flush();os.fsync(f.fileno())
                check()
                if create:
                    os.link(tmp,name,src_dir_fd=parent,dst_dir_fd=parent,follow_symlinks=False)
                    os.unlink(tmp,dir_fd=parent)
                else:os.replace(tmp,name,src_dir_fd=parent,dst_dir_fd=parent)
                try:os.fsync(parent)
                except OSError:pass
            finally:
                try:os.unlink(tmp,dir_fd=parent)
                except FileNotFoundError:pass
    return target
