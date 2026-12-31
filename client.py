"""DataRepo 下载器。直接运行 client.py，或 from client import fetch。"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable
from urllib.parse import quote, unquote, urlsplit

__all__ = ["fetch", "info", "list_bundles", "DataRepoError"]
_BLOCK = 1024 * 1024
_RETRIES = 3
_TIMEOUT = 30


class DataRepoError(Exception):
    """code 是稳定的错误标识。库调用不退出进程，也不读取标准输入。"""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _location(url: str) -> tuple[str, str]:
    try:
        if not isinstance(url, str) or any(ord(c) < 32 for c in url):
            raise ValueError
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname or u.username is not None:
            raise ValueError
        if u.port == 0 or "\\" in u.netloc or any(c.isspace() for c in u.netloc):
            raise ValueError
        path = quote(u.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if u.query:
            path += "?" + quote(u.query, safe="=&+%:/?@,;")
        return f"{u.scheme}://{u.netloc}", path
    except ValueError as exc:
        raise DataRepoError("URL", "请提供完整的 HTTP 或 HTTPS 地址。") from exc


def _connection(origin: str):
    u = urlsplit(origin)
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    return cls(u.hostname, u.port, timeout=_TIMEOUT)


class _Retry(Exception):
    """临时传输错误，与本地磁盘和内容校验错误分开处理。"""


@contextmanager
def _request(conn, path: str, headers: dict):
    try:
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
    except (OSError, http.client.HTTPException) as exc:
        raise _Retry(str(exc)) from exc
    with response:
        if response.status in (408, 429, 500, 502, 503, 504):
            raise _Retry(f"HTTP {response.status}")
        if response.status == 409:
            raise DataRepoError("CHANGED", "服务端文件已变化，请重新获取清单后再试。")
        if response.status not in (200, 206):
            raise DataRepoError("HTTP", f"HTTP {response.status}  {path}")
        if response.getheader("Content-Encoding", "identity").lower() != "identity":
            raise DataRepoError("HTTP", "服务端返回了非预期的内容编码。")
        yield response


def _read(response, size=None):
    try:
        return response.read(size)
    except (OSError, http.client.HTTPException) as exc:
        raise _Retry(str(exc)) from exc


def _retry(attempt, path, exc):
    if attempt >= _RETRIES:
        raise DataRepoError("NETWORK", f"下载失败 {path}  {exc}") from exc
    time.sleep(0.25 * 2**attempt)


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("JSON 键重复")
    return obj


def _json(url):
    origin, path = _location(url)
    for attempt in range(_RETRIES + 1):
        conn = _connection(origin)
        try:
            with _request(conn, path, {}) as res:
                if res.status != 200:
                    raise DataRepoError("HTTP", "清单请求没有返回完整内容。")
                return json.loads(_read(res).decode("utf-8-sig"), object_pairs_hook=_object)
        except _Retry as exc:
            _retry(attempt, path, exc)
        except (ValueError, RecursionError) as exc:
            raise DataRepoError("MANIFEST", f"无法读取 JSON 清单：{exc}") from exc
        finally:
            conn.close()


def _segment(name) -> bool:
    return (isinstance(name, str) and name not in ("", ".", "..")
            and not re.search(r"^[a-zA-Z]:|[/\\\x00-\x1f\ud800-\udfff]", name))


def _local_name(name) -> bool:
    if not _segment(name):
        return False
    if os.name == "nt":
        if hasattr(os.path, "isreserved"):
            return not os.path.isreserved(name)
        return (not name.endswith((" ", ".")) and not re.search(r'[<>:"|?*]', name)
                and not PureWindowsPath(name).is_reserved())
    return True


def _basic_fields(item, fields):
    if not isinstance(item, dict) or item.keys() != fields or not _segment(item.get("bundle_name")):
        raise DataRepoError("MANIFEST", "清单字段或资源包名无效。")
    path = item.get("path")
    if not isinstance(path, str) or (path and not all(map(_segment, path.split("/")))):
        raise DataRepoError("MANIFEST", "清单的虚拟目录无效。")


def list_bundles(url: str) -> list[dict]:
    """读取站点根地址或 index.json，返回的 manifest_url 可直接传给 fetch。"""
    origin, path = _location(url)
    if path not in ("/", "/index.json"):
        raise DataRepoError("URL", "请传入仓库根地址或 index.json 地址。")
    items = _json(origin + "/index.json")
    if not isinstance(items, list):
        raise DataRepoError("MANIFEST", "总清单应为 JSON 数组。")
    for item in items:
        _basic_fields(item, {"bundle_name", "path", "manifest_url"})
        expected = "/manifest/" + item["bundle_name"] + ".json"
        link = item["manifest_url"]
        if not isinstance(link, str) or unquote(link) != expected:
            raise DataRepoError("MANIFEST", "总清单里的清单地址无效。")
        item["manifest_url"] = origin + quote(expected)
    return items


def info(url: str) -> dict:
    """读取并校验单个资源包的清单，不下载 TAR。"""
    item = _json(url)
    _basic_fields(item, {"bundle_name", "path", "description", "rawdata_list"})
    if unquote(urlsplit(url).path.rsplit("/", 1)[-1]) != item["bundle_name"] + ".json":
        raise DataRepoError("MANIFEST", "清单文件名与包名不一致。")
    desc = item["description"]
    if not isinstance(desc, str) or not desc.strip() or re.search(r"[\x00\ud800-\udfff]", desc):
        raise DataRepoError("MANIFEST", "清单缺少有效的自述。")
    if not isinstance(item["rawdata_list"], list):
        raise DataRepoError("MANIFEST", "rawdata_list 应为数组。")
    seen = set()
    for entry in item["rawdata_list"]:
        if not isinstance(entry, dict) or entry.keys() != {"tar_path", "size", "sha256"}:
            raise DataRepoError("MANIFEST", "TAR 条目字段无效。")
        path, size, sha = entry["tar_path"], entry["size"], entry["sha256"]
        if (not isinstance(path, str) or path.count("/") != 1 or not path.endswith(".tar")
                or not all(map(_segment, path.split("/"))) or path.endswith("/.tar") or path in seen):
            raise DataRepoError("MANIFEST", f"无效或重复的 TAR 路径：{path!r}")
        seen.add(path)
        if (type(size) is not int or size < 0 or not isinstance(sha, str)
                or not re.fullmatch("[0-9a-fA-F]{64}", sha)):
            raise DataRepoError("MANIFEST", f"{path} 的文件大小或 SHA-256 无效。")
        entry["sha256"] = sha.lower()
    return item


class _Progress:
    def __init__(self, callback, total):
        self.callback = callback
        self.total = total
        self.start = time.monotonic()
        self.last = self.start
        self.received = 0
        self.completed = 0
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def check(self):
        if self.stop.is_set():
            raise DataRepoError("INTERRUPTED", "下载已停止。")

    def show(self, text):
        if self.callback:
            with self.lock:
                self.callback(text)

    def add(self, count, *, reused=False):
        if not self.callback:
            return
        with self.lock:
            self.completed += count
            if not reused:
                self.received += count
            now = time.monotonic()
            if self.total and (now - self.last >= 1 or self.completed == self.total):
                self.last = now
                speed = self.received / max(0.01, now - self.start)
                rem = (self.total - self.completed) / speed if speed else 0
                detail = f"  {speed / _BLOCK:.1f} MiB/s" if speed else ""
                if rem > 0:
                    detail += f"  预计剩余 {rem:.0f} 秒"
                self.callback(f"下载 {self.completed / self.total:.1%}  "
                              f"{self.completed / _BLOCK:.1f} MiB{detail}")


def _reparse(st):
    return (stat.S_ISLNK(st.st_mode) or
            bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def _plain_file(path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or _reparse(st):
        raise DataRepoError("CONFLICT", f"拒绝使用非独立普通文件：{path}")
    return st


def _hash_file(path, progress):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        buffer = memoryview(bytearray(min(4 * _BLOCK, os.fstat(stream.fileno()).st_size + 1)))
        while n := stream.readinto(buffer):
            progress.check()
            digest.update(buffer[:n])
    return digest


def _receive(origin, entry, part, progress):
    """只把连续前缀留在 .part 中，即使进程被打断，下次也能从其长度继续。"""
    path = "/rawdata/" + quote(entry["tar_path"])
    size, expected = entry["size"], entry["sha256"]
    etag = f'"{expected}"'
    st = _plain_file(part)
    if st and st.st_size > size:
        part.unlink()
        st = None
    digest = _hash_file(part, progress) if st else hashlib.sha256()
    pos = st.st_size if st else 0
    if st and pos == size and digest.hexdigest() != expected:
        part.unlink()
        pos, digest = 0, hashlib.sha256()
    if pos:
        progress.show(f"已保留 {pos:,} 字节  {entry['tar_path']}")
        progress.add(pos, reused=True)
    for attempt in range(_RETRIES + 1):
        progress.check()
        if pos == size and part.exists():
            break
        conn = _connection(origin)
        try:
            headers = {"Range": f"bytes={pos}-", "If-Range": etag} if pos else {}
            with _request(conn, path, headers) as res:
                if res.status == 206:
                    if not pos or res.getheader("Content-Range") != f"bytes {pos}-{size - 1}/{size}":
                        raise DataRepoError("HTTP", f"{path} 返回的分段范围错误。")
                else:
                    # 服务器可能忽略 Range 或版本已变，绝不能把 200 拼在已有数据之后。
                    if pos:
                        progress.add(-pos, reused=True)
                    pos, digest = 0, hashlib.sha256()
                if res.getheader("Content-Length") != str(size - pos):
                    raise DataRepoError("CHANGED", f"{path} 大小与清单不一致。")
                with part.open("ab" if pos else "wb") as out:
                    while pos < size:
                        progress.check()
                        block = _read(res, min(_BLOCK, size - pos))
                        if not block:
                            raise _Retry("连接提前关闭")
                        out.write(block)
                        digest.update(block)
                        pos += len(block)
                        progress.add(len(block))
            break
        except _Retry as exc:
            _retry(attempt, path, exc)
        finally:
            conn.close()
    if pos != size or digest.hexdigest() != expected:
        part.unlink(missing_ok=True)
        raise DataRepoError("INTEGRITY", f"{entry['tar_path']} 的 SHA-256 不匹配，已丢弃坏文件。")
    return part


class _TarInfo(tarfile.TarInfo):
    @classmethod
    def frombuf(cls, buf, encoding, errors):
        # tarfile.next() 会将首个成员之后的损坏头视为正常结束。
        try:
            return super().frombuf(buf, encoding, errors)
        except (tarfile.InvalidHeaderError, tarfile.TruncatedHeaderError) as exc:
            raise tarfile.ReadError(str(exc)) from exc


def _extract(archive, dest):
    """仅在全新暂存目录创建普通文件和目录，不释放链接、设备或权限位。"""
    previous = None
    try:
        with tarfile.open(archive, "r:*", encoding="utf-8", errors="strict", tarinfo=_TarInfo) as tf:
            while (member := tf.next()) is not None:
                tf.members.clear()
                path = PurePosixPath(member.name)
                if not path.parts and member.isdir():
                    continue
                if not path.parts or path.is_absolute() or not all(map(_local_name, path.parts)):
                    raise DataRepoError("ARCHIVE", f"包内路径不安全或本机无法表示：{member.name!r}")
                target = dest.joinpath(*path.parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile() or member.size < 0:
                    raise DataRepoError("ARCHIVE", f"仅支持普通文件和目录：{member.name!r}")
                if target.parent != previous:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    previous = target.parent
                with tf.extractfile(member) as src, target.open("xb") as out:
                    shutil.copyfileobj(src, out, _BLOCK)
    except (FileExistsError, IsADirectoryError, NotADirectoryError) as exc:
        raise DataRepoError("CONFLICT", f"包内文件路径冲突：{member.name!r}") from exc
    except (tarfile.TarError, EOFError, ValueError, OverflowError, RecursionError) as exc:
        raise DataRepoError("ARCHIVE", f"无法解包：{exc}") from exc


def _key(name):
    return hashlib.sha256(os.path.normcase(name).encode()).hexdigest()[:24]


@contextmanager
def _lock(path):
    """系统锁随进程退出释放，锁文件可复用。"""
    _plain_file(path)
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise DataRepoError("BUSY", "同一输出目录已有下载任务，请在任务完成后重试。") from exc
        yield


def _identity(st):
    return [st.st_dev, st.st_ino, st.st_mtime_ns]


def _is_ready(target, state, signature, *, optional=False):
    try:
        st = target.lstat()
    except FileNotFoundError:
        return False
    receipt = state / (_key(target.name) + ".json")
    if stat.S_ISDIR(st.st_mode) and not _reparse(st) and _plain_file(receipt):
        try:
            if json.loads(receipt.read_bytes()) == [signature, _identity(st)]:
                return True
        except ValueError:
            pass
    if optional:
        return False
    raise DataRepoError("CONFLICT", f"输出目录已存在或版本不同，未覆盖：{target}")


def _publish(staged, target, state, signature):
    if os.path.lexists(target):
        raise DataRepoError("CONFLICT", f"目标已存在，未覆盖：{target}")
    receipt = state / (_key(target.name) + ".json")
    # 记录绑定目录自身，先准备记录，最后一次改名即可使整个结果可用。
    with tempfile.NamedTemporaryFile(dir=state, delete=False) as tmp:
        tmp.write(json.dumps([signature, _identity(staged.stat())]).encode())
    Path(tmp.name).replace(receipt)
    staged.rename(target)


def _prepare(entries, obtain, jobs, tree, status):
    """最多提前下载 jobs 个 TAR，按清单顺序合并，未完成时保留全部断点。"""
    parts = []
    entries_iter = iter(entries)
    pending = deque()
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        def schedule():
            entry = next(entries_iter, None)
            if entry is not None:
                pending.append((entry, pool.submit(obtain, entry)))

        try:
            for _ in range(min(len(entries), jobs)):
                schedule()
            while pending:
                entry, future = pending.popleft()
                part = future.result()
                parts.append(part)
                schedule()
                if tree is not None:
                    status.show(f"解包  {entry['tar_path']}")
                    _extract(part, tree)
        finally:
            status.stop.set()
            for _, future in pending:
                future.cancel()
    return parts


def _publish_archives(entries, parts, packs, archives, state, tar_id):
    moved = []
    try:
        for entry, part in zip(entries, parts):
            target = packs / entry["tar_path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise DataRepoError("CONFLICT", f"TAR 路径冲突：{target}")
            part.rename(target)
            moved.append((target, part))
        _publish(packs, archives, state, tar_id)
    except BaseException:
        for target, part in moved:
            if target.exists():
                target.rename(part)
        raise


def _install(url, manifest, output, jobs, keep, extract, progress):
    name, entries = manifest["bundle_name"], manifest["rawdata_list"]
    if not _local_name(name) or name.casefold() == ".datarepo":
        raise DataRepoError("MANIFEST", f"本机不能使用这个包名：{name!r}")
    origin, _ = _location(url)
    parent = Path(output).expanduser().resolve()
    state = parent / ".datarepo"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _reparse(state.lstat()):
        raise DataRepoError("CONFLICT", "工作目录 .datarepo 不能是链接。")
    raw = (not extract) or keep
    if raw and any(not all(map(_local_name, e["tar_path"].split("/"))) for e in entries):
        raise DataRepoError("MANIFEST", "本机无法保存清单中的 TAR 路径。")
    data, archives = parent / name, parent / (name + ".tars")
    fingerprint = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()
    data_id, tar_id = "data:" + fingerprint, "tars:" + fingerprint
    result = {"bundle_name": name, "path": str(data if extract else archives),
              "verified": False, "cached": False}
    if raw:
        result["archives"] = str(archives)
    status = _Progress(progress, sum(e["size"] for e in entries))
    key = _key(name)
    with _lock(state / (_key(name.casefold()) + ".lock")):
        need_data = extract and not _is_ready(data, state, data_id)
        have_raw = _is_ready(archives, state, tar_id, optional=not raw)
        need_raw = raw and not have_raw
        if not need_data and not need_raw:
            result["cached"] = True
            status.show("复用本地已完成的下载。")
            return result

        def obtain(entry):
            status.check()
            path = entry["tar_path"]
            if have_raw:
                part = archives / path
                if (part.resolve() != part or not _plain_file(part)
                        or _hash_file(part, status).hexdigest() != entry["sha256"]):
                    raise DataRepoError("INTEGRITY", f"本地归档已变化：{part}")
                status.add(entry["size"], reused=True)
                return part
            part = state / f"{key}-{_key(path)}-{entry['sha256']}.part"
            return _receive(origin, entry, part, status)

        status.show(f"{name}  {len(entries)} 个 TAR  {status.total / _BLOCK:.1f} MiB")
        with tempfile.TemporaryDirectory(dir=state) as tmp:
            tree = Path(tmp) / "data"
            tree.mkdir()
            parts = _prepare(entries, obtain, jobs or 4, tree if need_data else None, status)
            result["verified"] = True
            if need_raw:
                packs = Path(tmp) / "archives"
                packs.mkdir()
                _publish_archives(entries, parts, packs, archives, state, tar_id)
            if need_data:
                # 只复用所有 TAR 合并后唯一的同名根目录，保留任何更深的层级。
                with os.scandir(tree) as children:
                    first = next(children, None)
                    if (first and first.name == name and first.is_dir()
                            and next(children, None) is None):
                        tree = tree / name
                _publish(tree, data, state, data_id)
            if not have_raw and not need_raw:
                for part in parts:
                    part.unlink()
    return result


def _get(url, output=".", *, jobs=None, keep=False, extract=True, progress=None):
    if jobs is not None and (type(jobs) is not int or not 1 <= jobs <= 16):
        raise DataRepoError("USAGE", "并发数应在 1 到 16 之间。")
    try:
        return _install(url, info(url), output, jobs, keep, extract, progress)
    except OSError as exc:
        raise DataRepoError("IO", f"本地文件操作失败：{exc}") from exc


def fetch(url: str, output: str | Path = ".", *, jobs: int | None = None, keep: bool = False,
          extract: bool = True, progress: Callable[[str], None] | None = None) -> Path:
    """把资源准备到 output 下，返回就绪目录。重复调用会复用同一版本。"""
    return Path(_get(url, output, jobs=jobs, keep=keep, extract=extract, progress=progress)["path"])


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise DataRepoError("USAGE", message)


def _cli(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = _Parser(description="从 DataRepo 下载并准备资源。")
    cmd = parser.add_subparsers(dest="command", required=True)
    for action, help_text in (("list", "列出资源包"), ("info", "查看一份清单"), ("get", "下载资源包")):
        sub = cmd.add_parser(action, help=help_text)
        sub.add_argument("url", help="仓库根地址" if action == "list" else "清单 URL")
        sub.add_argument("--json", action="store_true", help="输出机器可读的 JSON")
    get = cmd.choices["get"]
    get.add_argument("-o", "--output", default=".", help="输出父目录，默认当前目录")
    get.add_argument("-j", "--jobs", type=int, help="并发上限（1 至 16），默认自动")
    mode = get.add_mutually_exclusive_group()
    mode.add_argument("--keep", action="store_true", help="解包后同时保留 TAR")
    mode.add_argument("--no-extract", action="store_true", help="仅下载 TAR")

    def progress(message):
        print(message, file=sys.stderr, flush=True)

    try:
        args = parser.parse_args(argv)
        if args.command == "get":
            result = _get(args.url, args.output, jobs=args.jobs, keep=args.keep,
                          extract=not args.no_extract, progress=None if args.json else progress)
            text = result["path"]
        elif args.command == "info":
            result = info(args.url)
            text = json.dumps(result, ensure_ascii=False, indent=2)
        else:
            items = list_bundles(args.url)
            result = {"bundles": items}
            text = "\n".join(f"{b['bundle_name']}\t{b['manifest_url']}" for b in items)
        print(json.dumps({"ok": True, **result}, ensure_ascii=False) if args.json else text)
        return 0
    except (DataRepoError, KeyboardInterrupt) as exc:
        code = exc.code if isinstance(exc, DataRepoError) else "INTERRUPTED"
        message = str(exc) or "下载中断，重新执行可续传。"
        if "--json" in argv:
            print(json.dumps({"ok": False, "code": code, "message": message}, ensure_ascii=False))
        else:
            print(f"[{code}] {message}", file=sys.stderr)
        return 130 if code == "INTERRUPTED" else 2 if code == "USAGE" else 1


if __name__ == "__main__":
    for out in (sys.stdout, sys.stderr):
        out.reconfigure(encoding="utf-8", errors="backslashreplace")
    raise SystemExit(_cli())
