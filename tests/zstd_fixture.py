"""Compress a synthetic fixture the way Codex compresses a finished rollout: in place, to .zst."""
import os
import subprocess
from pathlib import Path

from sources import transcript_io


def _stdlib():
    try:
        from compression import zstd  # Python 3.14+
        return zstd
    except ImportError:
        return None


def zstd_available():
    """Whether this machine can write a .zst fixture (anything that writes one also reads it)."""
    return _stdlib() is not None or transcript_io.zstd_command() is not None


def compress(data: bytes) -> bytes:
    stdlib = _stdlib()
    if stdlib is not None:
        return stdlib.compress(data)
    command = transcript_io.zstd_command()
    return subprocess.run([command, "-q", "-c"], input=data, capture_output=True, check=True).stdout


def compress_in_place(path) -> Path:
    """Replace path with path.zst holding the same content and the same mtime."""
    path = Path(path)
    target = path.with_name(path.name + ".zst")
    target.write_bytes(compress(path.read_bytes()))
    st = path.stat()
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
    path.unlink()
    return target
