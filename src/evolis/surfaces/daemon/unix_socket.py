"""Owner-only Unix socket creation and kernel peer authentication."""

import ctypes
import os
import socket
import stat
import struct
import sys
from pathlib import Path

__all__ = ['bind_listener', 'peer_uid']


def bind_listener(path: Path) -> socket.socket:
    """Bind without removing an existing path, and restrict mode before listen."""
    if sys.platform not in {'linux', 'darwin'}:
        raise NotImplementedError('No supported peer authentication on this platform')
    path.parent.mkdir(mode=0o700, exist_ok=True)
    directory = path.parent.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077:
        raise PermissionError('RPC socket requires a private owner-controlled directory')
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    bound = False
    try:
        listener.bind(str(path))
        bound = True
        path.chmod(0o600)
        return listener
    except BaseException:
        listener.close()
        if bound:
            path.unlink(missing_ok=True)
        raise


def peer_uid(peer: socket.socket) -> int:
    if sys.platform == 'linux':
        credentials = struct.Struct('iII')
        _, uid, _ = credentials.unpack(peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
        return uid
    if sys.platform == 'darwin':
        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        getpeereid = ctypes.CDLL(None, use_errno=True).getpeereid
        getpeereid.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)]
        getpeereid.restype = ctypes.c_int
        if getpeereid(peer.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
            raise OSError(ctypes.get_errno(), 'Cannot authenticate Unix RPC peer')
        return uid.value
    raise NotImplementedError('No supported peer authentication on this platform')
