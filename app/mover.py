#!/usr/bin/env python3
"""Moves files/, fast/ and incoming/ from one store folder to another. Runs in a throwaway container that sees only
those two folders (/old and /new, no network), started by the host helper (host/host.sh).

Why it is careful: the folders are on drives the owner chose, and someone may have put links in them. So links are never
followed (they are skipped and logged), a top-level folder that is itself a link is refused, nothing at the destination
is overwritten, and the originals are only removed once every copy is complete. If anything fails, the files this run
put at the destination are removed again (or renamed back) and the originals are untouched.

Usage: mover.py OLD NEW. Progress goes to stdout as one JSON object per line (at most one a second); the host helper
copies it into the app's run folder. The last line says phase "done" or "error"."""
import json
import os
import shutil
import stat
import sys
import time

NAMES = ('files', 'fast', 'incoming')
_last = [0.0]


def say(obj, force=False):
    now = time.monotonic()
    if force or now - _last[0] >= 1:
        _last[0] = now
        print(json.dumps(obj), flush=True)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def plan(old, new):
    """What to move: (names, files [(src, dst, size)], dirs to make, skipped links). Refuses unsafe folders."""
    names, files, dirs, skipped = [], [], [], []
    for n in NAMES:
        src, dst = os.path.join(old, n), os.path.join(new, n)
        try:
            st = os.lstat(src)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise RuntimeError(f'{n} in the old place is a link or not a folder; refusing to move it')
        try:
            dt = os.lstat(dst)
        except FileNotFoundError:
            dt = None
        if dt is not None:
            if stat.S_ISLNK(dt.st_mode) or not stat.S_ISDIR(dt.st_mode):
                raise RuntimeError(f'{n} at the new place is a link or not a folder; refusing')
            if os.listdir(dst):
                raise RuntimeError(f'{n} at the new place is not empty; refusing to mix files')
        names.append(n)
        dirs.append(dst)
        for root, dnames, fnames in os.walk(src, followlinks=False):
            rel = os.path.relpath(root, src)
            keep = []
            for d in dnames:
                p = os.path.join(root, d)
                if os.path.islink(p):
                    skipped.append(p)
                    log('skipped (a link):', p)
                else:
                    keep.append(d)
                    dirs.append(os.path.normpath(os.path.join(dst, rel, d)))
            dnames[:] = keep
            for f in fnames:
                p = os.path.join(root, f)
                st = os.lstat(p)
                if not stat.S_ISREG(st.st_mode):
                    skipped.append(p)
                    log('skipped (a link or not a normal file):', p)
                    continue
                files.append((p, os.path.normpath(os.path.join(dst, rel, f)), st.st_size, st.st_dev))
    return names, files, dirs, skipped


def copy_one(src, dst, state):
    part = dst + '.part'
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    state['created'].append(part)
    with os.fdopen(fd, 'wb') as out, open(src, 'rb') as inp:
        while True:
            block = inp.read(1024 * 1024)
            if not block:
                break
            out.write(block)
            state['done'] += len(block)
            say({'phase': 'moving files', 'bytes_done': state['done'], 'bytes_total': state['total']})
    shutil.copystat(src, part)             # keeps the mtime: it is how a file counts as already here
    os.replace(part, dst)
    state['created'].remove(part)
    state['created'].append(dst)


def move(old, new):
    names, files, dirs, skipped = plan(old, new)
    state = {'done': 0, 'total': sum(f[2] for f in files), 'created': []}
    renamed, copied, made = [], [], []
    say({'phase': 'moving files', 'bytes_done': 0, 'bytes_total': state['total']}, force=True)
    try:
        for d in dirs:
            if not os.path.isdir(d):
                os.makedirs(d, mode=0o755)
                made.append(d)
        dest_dev = {}
        for src, dst, size, dev in files:
            if os.path.lexists(dst):
                raise RuntimeError(f'{dst} already exists; refusing to overwrite it')
            top = os.path.dirname(dst)
            if top not in dest_dev:
                dest_dev[top] = os.stat(top).st_dev
            if dest_dev[top] == dev:
                os.rename(src, dst)
                renamed.append((src, dst))
                state['done'] += size
                say({'phase': 'moving files', 'bytes_done': state['done'], 'bytes_total': state['total']})
            else:
                copy_one(src, dst, state)
                copied.append(src)
    except BaseException:
        for src, dst in reversed(renamed):
            try:
                os.rename(dst, src)
            except OSError:
                pass
        for p in reversed(state['created']):
            try:
                os.remove(p)
            except OSError:
                pass
        for d in reversed(made):
            try:
                os.rmdir(d)
            except OSError:
                pass
        raise
    # Everything is in place: now the originals of the copies go, then any folders left empty
    for src in copied:
        try:
            os.remove(src)
        except OSError as e:
            log('could not remove the original', src, e)
    for n in names:
        for root, _, _ in os.walk(os.path.join(old, n), topdown=False, followlinks=False):
            try:
                os.rmdir(root)
            except OSError:
                pass                       # not empty: it holds a skipped link, or the folder was in use
    return len(skipped)


def main(argv):
    if len(argv) != 3:
        print('usage: mover.py OLD NEW', file=sys.stderr)
        return 2
    try:
        n = move(argv[1], argv[2])
    except BaseException as e:
        say({'phase': 'error', 'error': f'{type(e).__name__}: {e}'}, force=True)
        return 1
    say({'phase': 'done', 'skipped': n}, force=True)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
