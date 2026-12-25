"""New Worker result paths and descriptor-relative artifact access."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


def worker_dir(plan, worker):
    if not re.fullmatch(r'P[1-9][0-9]*|unplanned', plan or 'unplanned') or not re.fullmatch(r'W[1-9][0-9]*', worker):
        raise ValueError('Invalid Worker artifact namespace')
    return Path('results', plan or 'unplanned', worker)


@contextmanager
def directory(base, parts, *, create=False):
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(base, flags)
    try:
        for part in parts:
            if part in ('', '.', '..') or '/' in part:
                raise ValueError('Invalid directory component')
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    os.fsync(fd)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def regular(directory_fd, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f'{name} must be a regular file with one link')
        yield stream, info


def snapshot(base, relative, number):
    """Copy a result file as the round's own. The caller holds the project's lock and has no report of this round yet."""
    source = Path(relative)
    target = f'{source.stem}_round{number}{source.suffix}'
    with directory(base, source.parent.parts) as folder:
        with regular(folder, source.name) as (stream, _):
            content = stream.read()
        try:
            with regular(folder, target) as (saved, _):
                # One which differs is of a report that could not be saved, so no state names it.
                if saved.read() == content:
                    return source.with_name(target).as_posix(), hashlib.sha256(content).hexdigest()
        except FileNotFoundError:
            pass
        temp = f'.report-{uuid4().hex}.tmp'
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=folder)
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(content)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, target, src_dir_fd=folder, dst_dir_fd=folder)
            os.fsync(folder)
        except BaseException:
            try:
                os.unlink(temp, dir_fd=folder)
            except FileNotFoundError:
                pass
            raise
    return source.with_name(target).as_posix(), hashlib.sha256(content).hexdigest()
