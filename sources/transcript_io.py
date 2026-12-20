"""Open a session file whether its agent left it plain or compressed it with zstd.

Codex compresses rollouts it is no longer writing: `rollout-<date>-<id>.jsonl` becomes
`rollout-<date>-<id>.jsonl.zst` in the same directory, including rollouts of threads the
Codex app still shows as open. On the maintainer's machine that was most of the Codex
library. A compressed rollout is the same record as before, so every reader treats it as
the same file: line numbers, byte offsets and therefore `[L#]` anchors and cursors are
coordinates in the *decompressed* content, which is exactly the content the plain file
held. Nothing here ever writes to a source file or next to one.

Two ways in:

- `open_binary(path)` / `open_text(path)`: the whole content, seekable. A compressed file
  is decompressed once into memory and kept in a small cache keyed by the file's
  (size, mtime_ns), so the several reads one request makes cost one decompression.
- `open_stream(path)`: forward-only, for readers that need only the first lines (the
  session_meta record, the subagent check). A compressed file is decompressed only as far
  as it is read.

Decompression uses, in order, the system's libzstd through ctypes, the standard library's
`compression.zstd` (Python 3.14+), the `zstandard` package if it happens to be installed,
and finally the `zstd` command. Python 3.9+ standard library only: none of them
is a dependency, and when none is present a compressed file raises `Unreadable` (an
OSError, which every reader already treats as an unreadable file).
"""
import ctypes
import ctypes.util
import fnmatch
import io
import os
import shutil
import subprocess
import threading
from collections import OrderedDict
from pathlib import Path

COMPRESSED_SUFFIX = ".jsonl.zst"
PLAIN_SUFFIX = ".jsonl"

# Whole decompressed files kept for reuse. One Codex rollout is usually a few MB; a
# handful of archives reach hundreds. A file larger than the budget is decompressed for
# each open instead of evicting everything else.
CACHE_BUDGET_BYTES = 256 * 1024 * 1024

# Where a `zstd` command or libzstd lives when a GUI or background launcher (Hammerspoon,
# launchd) did not inherit the shell's PATH.
_FALLBACK_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")
_LIB_CANDIDATES = ("/opt/homebrew/lib/libzstd.dylib", "/usr/local/lib/libzstd.dylib",
                   "/opt/homebrew/opt/zstd/lib/libzstd.dylib")


class Unreadable(OSError):
    """A compressed file this machine cannot decompress, or a corrupt one."""


def is_compressed(path) -> bool:
    return os.fspath(path).endswith(COMPRESSED_SUFFIX)


def logical_name(path) -> str:
    """The file name as the plain file was called: the `.zst` suffix removed."""
    name = Path(path).name
    return name[:-len(".zst")] if name.endswith(COMPRESSED_SUFFIX) else name


def logical_stem(path) -> str:
    """The name without `.jsonl` or `.jsonl.zst`, as Path.stem gives for a plain file."""
    name = logical_name(path)
    return name[:-len(PLAIN_SUFFIX)] if name.endswith(PLAIN_SUFFIX) else Path(name).stem


def current_path(path):
    """The file a recorded path names now: its `.zst` twin once Codex compressed it in place.

    Cursors and history coordinates name the file they were taken on. Compression keeps the
    content and so every line and byte coordinate; only the name gains `.zst`.
    """
    path = Path(path)
    if path.name.endswith(PLAIN_SUFFIX) and not path.exists():
        twin = path.with_name(path.name + ".zst")
        if twin.exists():
            return twin
    return path


_real_paths = {}


def real(path):
    """Path(path).resolve(), remembered for the life of the process.

    Listings resolve every rollout of the library, several times per request; a rollout's
    real path does not change while it exists.
    """
    key = os.fspath(path)
    found = _real_paths.get(key)
    if found is None:
        if len(_real_paths) > 200_000:
            _real_paths.clear()
        found = _real_paths[key] = Path(key).resolve()
    return found


def rglob(root, pattern):
    """root.rglob(pattern) for a `*.jsonl` pattern, plus the compressed `*.jsonl.zst` twins.

    One walk serves both names, and a directory is listed again only when its mtime
    changed (an entry was added, removed or renamed), so a process that asks for the same
    tree many times - a Codex history resolve asks once per candidate boundary - pays for
    the listing once. Like Path.rglob, symlinked directories are not followed.
    """
    patterns = [pattern]
    if pattern.endswith(PLAIN_SUFFIX):
        patterns.append(pattern + ".zst")
    for directory, names in _walk(os.fspath(root)):
        for name in names:
            if any(fnmatch.fnmatchcase(name, p) for p in patterns):
                yield Path(directory, name)


_listings = {}  # directory -> (mtime_ns, file names, subdirectory names)
_listings_lock = threading.Lock()


def _walk(top):
    stack = [top]
    while stack:
        directory = stack.pop()
        try:
            mtime = os.stat(directory).st_mtime_ns
        except OSError:
            continue
        with _listings_lock:
            held = _listings.get(directory)
        if held is None or held[0] != mtime:
            files, dirs = [], []
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            continue
                        (dirs if is_dir else files).append(entry.name)
            except OSError:
                continue
            held = (mtime, tuple(files), tuple(dirs))
            with _listings_lock:
                if len(_listings) > 100_000:
                    _listings.clear()
                _listings[directory] = held
        yield directory, held[1]
        stack.extend(os.path.join(directory, name) for name in held[2])


# ---------- decompression backends ----------

def _stdlib():
    try:
        from compression import zstd  # Python 3.14+
        return zstd
    except ImportError:
        return None


def _zstandard():
    try:
        import zstandard
        return zstandard
    except ImportError:
        return None


class _LibZstd:
    """The few streaming calls of libzstd, through ctypes."""

    CHUNK = 1 << 14  # compressed bytes fed per call: a head read stops early

    class _In(ctypes.Structure):
        _fields_ = [("src", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t)]

    class _Out(ctypes.Structure):
        _fields_ = [("dst", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t)]

    def __init__(self, lib):
        self.lib = lib
        lib.ZSTD_createDStream.restype = ctypes.c_void_p
        lib.ZSTD_freeDStream.argtypes = [ctypes.c_void_p]
        lib.ZSTD_initDStream.argtypes = [ctypes.c_void_p]
        lib.ZSTD_initDStream.restype = ctypes.c_size_t
        lib.ZSTD_decompressStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(self._Out),
                                              ctypes.POINTER(self._In)]
        lib.ZSTD_decompressStream.restype = ctypes.c_size_t
        lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
        lib.ZSTD_isError.restype = ctypes.c_uint
        lib.ZSTD_getErrorName.argtypes = [ctypes.c_size_t]
        lib.ZSTD_getErrorName.restype = ctypes.c_char_p
        lib.ZSTD_DStreamOutSize.restype = ctypes.c_size_t
        self.out_size = lib.ZSTD_DStreamOutSize()

    def chunks(self, handle):
        """Yield decompressed chunks of an open compressed file, lazily."""
        lib = self.lib
        stream = lib.ZSTD_createDStream()
        if not stream:
            raise Unreadable("libzstd could not allocate a decompression stream")
        try:
            lib.ZSTD_initDStream(stream)
            out_buf = ctypes.create_string_buffer(self.out_size)
            pending = 0  # nonzero: the current frame is not finished
            while True:
                data = handle.read(self.CHUNK)
                if not data:
                    if pending:
                        raise Unreadable("compressed file ends inside a frame")
                    return
                src = ctypes.create_string_buffer(data, len(data))
                inp = self._In(ctypes.cast(src, ctypes.c_void_p), len(data), 0)
                while True:
                    out = self._Out(ctypes.cast(out_buf, ctypes.c_void_p), self.out_size, 0)
                    pending = lib.ZSTD_decompressStream(stream, ctypes.byref(out), ctypes.byref(inp))
                    if lib.ZSTD_isError(pending):
                        raise Unreadable("zstd: " + lib.ZSTD_getErrorName(pending).decode("ascii", "replace"))
                    if out.pos:
                        yield out_buf.raw[:out.pos]
                    # Input consumed and the output buffer not full: nothing more to flush.
                    if inp.pos >= inp.size and out.pos < out.size:
                        break
        finally:
            lib.ZSTD_freeDStream(stream)


_lib_state = {"done": False, "value": None}


def _libzstd():
    if not _lib_state["done"]:
        _lib_state["done"] = True
        names = [ctypes.util.find_library("zstd"), *_LIB_CANDIDATES]
        for name in names:
            if not name:
                continue
            try:
                _lib_state["value"] = _LibZstd(ctypes.CDLL(name))
                break
            except (OSError, AttributeError):
                continue
    return _lib_state["value"]


def zstd_command():
    """Absolute path of the `zstd` command, or None. Also what ripgrep's -z needs on PATH."""
    found = shutil.which("zstd")
    if found:
        return found
    for directory in _FALLBACK_DIRS:
        candidate = os.path.join(directory, "zstd")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _no_backend():
    return Unreadable("cannot read a zstd-compressed session: install zstd "
                      "(the command or its library) or use Python 3.14+")


class _ChunkReader(io.RawIOBase):
    """A forward-only raw stream over an iterator of byte chunks."""

    def __init__(self, chunks, on_close=None):
        self._chunks = chunks
        self._rest = b""
        self._on_close = on_close

    def readable(self):
        return True

    def readinto(self, buffer):
        while not self._rest:
            try:
                self._rest = next(self._chunks)
            except StopIteration:
                return 0
        n = min(len(buffer), len(self._rest))
        buffer[:n] = self._rest[:n]
        self._rest = self._rest[n:]
        return n

    def close(self):
        if not self.closed:
            try:
                if self._on_close is not None:
                    self._on_close()
            finally:
                super().close()


def _command_stream(path):
    command = zstd_command()
    if command is None:
        raise _no_backend()
    try:
        proc = subprocess.Popen([command, "-dcq", "--", os.fspath(path)], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    except OSError as exc:
        raise Unreadable(f"zstd could not start: {exc}") from exc

    def chunks():
        while True:
            data = proc.stdout.read(1 << 17)
            if not data:
                break
            yield data
        if proc.wait() != 0:
            raise Unreadable(f"zstd failed to decompress {path}")

    def stop():
        proc.stdout.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait()

    return _ChunkReader(chunks(), on_close=stop)


def _raw_stream(path):
    """A forward-only raw stream of the decompressed content."""
    # libzstd first: on the maintainer's library it read rollout heads 3x faster than
    # compression.zstd, and a scan reads the head of every rollout.
    lib = _libzstd()
    if lib is not None:
        handle = open(path, "rb")
        chunks = lib.chunks(handle)

        def stop():
            try:
                chunks.close()  # frees the decompression stream
            finally:
                handle.close()

        return _ChunkReader(chunks, on_close=stop)
    stdlib = _stdlib()
    if stdlib is not None:
        try:
            return stdlib.ZstdFile(os.fspath(path), "rb")
        except stdlib.ZstdError as exc:
            raise Unreadable(str(exc)) from exc
    package = _zstandard()
    if package is not None:
        handle = open(path, "rb")
        try:
            return package.ZstdDecompressor().stream_reader(handle, read_across_frames=True,
                                                            closefd=True)
        except TypeError:  # an older zstandard without these options
            return package.ZstdDecompressor().stream_reader(handle)
    return _command_stream(path)


class _StreamErrors(io.BufferedReader):
    """Report any backend's decompression error as Unreadable."""

    def read(self, *args):
        try:
            return super().read(*args)
        except Unreadable:
            raise
        except Exception as exc:  # a backend's own error type for corrupt input
            raise Unreadable(f"cannot decompress: {exc}") from exc

    def readline(self, *args):
        try:
            return super().readline(*args)
        except Unreadable:
            raise
        except Exception as exc:
            raise Unreadable(f"cannot decompress: {exc}") from exc

    def __next__(self):
        line = self.readline()
        if not line:
            raise StopIteration
        return line


# ---------- whole-content cache ----------

_cache = OrderedDict()  # (real path, size, mtime_ns) -> bytes
_cache_bytes = [0]
_cache_lock = threading.Lock()


def _stamp(path):
    st = os.stat(path)
    return (os.path.realpath(path), st.st_size, st.st_mtime_ns)


def _decompress(path) -> bytes:
    key = _stamp(path)
    with _cache_lock:
        data = _cache.get(key)
        if data is not None:
            _cache.move_to_end(key)
            return data
    with open_stream(path) as stream:
        data = stream.read()
    if len(data) <= CACHE_BUDGET_BYTES:
        with _cache_lock:
            if key not in _cache:
                _cache[key] = data
                _cache_bytes[0] += len(data)
            while _cache_bytes[0] > CACHE_BUDGET_BYTES and _cache:
                _, old = _cache.popitem(last=False)
                _cache_bytes[0] -= len(old)
    return data


def clear_cache():
    with _cache_lock:
        _cache.clear()
        _cache_bytes[0] = 0


# ---------- public openers ----------

def open_stream(path):
    """Forward-only binary reader of the content; read only as far as you need."""
    if not is_compressed(path):
        return open(path, "rb")
    raw = _raw_stream(path)
    return _StreamErrors(raw if isinstance(raw, io.RawIOBase) else _Adapter(raw))


class _Adapter(io.RawIOBase):
    """Make a backend's own reader (ZstdFile, zstandard's reader) a RawIOBase."""

    def __init__(self, inner):
        self._inner = inner

    def readable(self):
        return True

    def readinto(self, buffer):
        data = self._inner.read(len(buffer))
        n = len(data)
        buffer[:n] = data
        return n

    def close(self):
        if not self.closed:
            try:
                self._inner.close()
            finally:
                super().close()


def open_binary(path):
    """Seekable binary reader of the whole content."""
    if not is_compressed(path):
        return open(path, "rb")
    return io.BytesIO(_decompress(path))


def open_text(path, errors="replace"):
    """Text reader of the whole content, as open(path, 'r', encoding='utf-8') gives."""
    if not is_compressed(path):
        return open(path, "r", encoding="utf-8", errors=errors)
    return io.TextIOWrapper(open_binary(path), encoding="utf-8", errors=errors)


def content_size(path) -> int:
    """Bytes of content: the file size, or the decompressed size of a compressed file.

    A compressed file's size is read from its frame headers when every frame records it,
    which zstd does by default, so a rollout too large for the cache is not decompressed
    just to learn its size.
    """
    if not is_compressed(path):
        return os.path.getsize(path)
    try:
        declared = _declared_size(path)
    except OSError:
        declared = None
    return declared if declared is not None else len(_decompress(path))


_ZSTD_MAGIC = 0xFD2FB528


def _declared_size(path):
    """Sum of the content sizes the frames declare, or None if any frame does not declare one."""
    total = 0
    with open(path, "rb") as f:
        while True:
            head = f.read(4)
            if not head:
                return total
            if len(head) < 4:
                return None
            magic = int.from_bytes(head, "little")
            if magic & 0xFFFFFFF0 == 0x184D2A50:  # skippable frame
                size = f.read(4)
                if len(size) < 4:
                    return None
                f.seek(int.from_bytes(size, "little"), os.SEEK_CUR)
                continue
            if magic != _ZSTD_MAGIC:
                return None
            descriptor = f.read(1)
            if not descriptor:
                return None
            fhd = descriptor[0]
            single_segment = (fhd >> 5) & 1
            fcs_bytes = (1 if single_segment else 0, 2, 4, 8)[fhd >> 6]
            skip = (0 if single_segment else 1) + (0, 1, 2, 4)[fhd & 3]
            f.seek(skip, os.SEEK_CUR)
            if not fcs_bytes:
                return None
            raw = f.read(fcs_bytes)
            if len(raw) < fcs_bytes:
                return None
            total += int.from_bytes(raw, "little") + (256 if fcs_bytes == 2 else 0)
            while True:  # blocks
                header = f.read(3)
                if len(header) < 3:
                    return None
                value = int.from_bytes(header, "little")
                kind, size = (value >> 1) & 3, value >> 3
                if kind == 3:
                    return None
                f.seek(1 if kind == 1 else size, os.SEEK_CUR)
                if value & 1:
                    break
            if (fhd >> 2) & 1:
                f.seek(4, os.SEEK_CUR)


def first_line(path, limit=16 * 1024 * 1024) -> bytes:
    """The first line of the content (with its newline), reading no further than needed."""
    with open_stream(path) as stream:
        return stream.readline(limit)


def search_zip_env():
    """Environment for a ripgrep run with -z: the `zstd` command on PATH, or None if absent."""
    command = zstd_command()
    if command is None:
        return None
    env = dict(os.environ)
    directory = os.path.dirname(command)
    parts = env.get("PATH", "").split(os.pathsep) if env.get("PATH") else []
    if directory not in parts:
        env["PATH"] = os.pathsep.join([directory, *parts])
    return env
