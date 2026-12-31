"""检查 datarepo 的目录、TAR 哈希、清单引用和对外目录。Python 3.10+。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tarfile
import tempfile
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from threading import Event, Lock
from time import monotonic
from typing import Callable, TextIO

ReportError = Callable[[str, str, str], None]
# 相对 rawdata 的路径 -> (字节数, SHA-256)，仅服务直接加载时摘要为 None。
Inventory = dict[str, tuple[int, str | None]]
ManifestStore = dict[str, tuple[dict, bytes]]
# TAR 元数据指纹、实测 SHA-256、目录索引指纹。仅用于复用可重建的结果。
HashCache = dict[str, tuple[bytes, str, bytes | None]]
INDEX_VERSION = 2


@dataclass
class Snapshot:
    """直接把检查过的 TAR 信息和清单交给 HTTP 服务，避免再次扫描。"""
    archives: dict[str, os.stat_result] = field(default_factory=dict)
    manifests: ManifestStore = field(default_factory=dict)
    indexes: set[str] | None = None


def _link_stat(info: os.stat_result) -> bool:
    # Python 3.10 尚无 Path.is_junction()，Windows 上直接检查重解析点。
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def is_link(path: Path) -> bool:
    try:
        return _link_stat(path.lstat())
    except FileNotFoundError:
        return False


def same_tar(before: os.stat_result, now: os.stat_result, *, by_fd: bool = False) -> bool:
    # Windows 上 fstat 的 ctime 可能与 lstat 不同。只在两边都来自路径时比较。
    return (
        stat.S_ISREG(now.st_mode)
        and not _link_stat(now)
        and os.path.samestat(before, now)
        and before.st_size == now.st_size
        and before.st_mtime_ns == now.st_mtime_ns
        and ((by_fd and os.name == "nt") or before.st_ctime_ns == now.st_ctime_ns)
    )


def _cache_tag(name: str, info: os.stat_result, sha: str) -> bytes:
    # Windows 的设备号和文件 ID 可能超出 SQLite 整数范围。把实测摘要也纳入指纹，
    # 使缓存中偶然损坏的摘要不能直接充当“命中”。缓存不能检测元数据未变的内容损坏。
    fields = (name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, sha)
    return hashlib.blake2s(repr(fields).encode(), digest_size=16).digest()


def _load_cache(path: Path, emit: Callable[[str], None]) -> HashCache:
    try:
        if path.exists():
            with closing(open_index(path)) as db:
                return {name: (tag, sha, index_tag) for name, tag, sha, index_tag in
                        db.execute("SELECT tar_path, tag, sha256, index_tag FROM hashes")}
    except (sqlite3.Error, OSError, ValueError) as exc:
        emit(f"[CACHE_WARNING] 无法读取哈希缓存，将重新计算：{exc}")
    return {}


def _save_cache(path: Path, records: HashCache, emit: Callable[[str], None]) -> None:
    try:
        if is_link(path.parent) or is_link(path):
            raise OSError("缓存目录及文件不能是链接")
        path.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as temp:
            stage = Path(temp) / path.name
            with closing(sqlite3.connect(stage)) as db:
                db.execute("CREATE TABLE hashes (tar_path TEXT PRIMARY KEY, tag BLOB, sha256 TEXT, index_tag BLOB)")
                db.executemany("INSERT INTO hashes VALUES (?, ?, ?, ?)",
                               ((name, *record) for name, record in records.items()))
                db.commit()
            stage.replace(path)
    except (sqlite3.Error, OSError, ValueError) as exc:
        emit(f"[CACHE_WARNING] 无法保存哈希缓存，下次检查可能需要重新计算：{exc}")


def _hash_tar(path: Path, before: os.stat_result, advance: Callable[[int], None] | None = None) -> str | None:
    digest = hashlib.sha256()
    size = 0
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not same_tar(before, os.fstat(stream.fileno()), by_fd=True):
            return None
        buffer = memoryview(bytearray(min(4 * 1024 * 1024, before.st_size + 1)))
        while n := stream.readinto(buffer):
            size += n
            if size > before.st_size:
                return None
            digest.update(buffer[:n])
            if advance is not None:
                advance(n)
        if size != before.st_size or not same_tar(before, os.fstat(stream.fileno()), by_fd=True):
            return None
    return digest.hexdigest()


def open_index(path: Path) -> sqlite3.Connection:
    """只读打开已有的目录索引，不跟随索引目录或文件的链接。"""
    if is_link(path.parent) or is_link(path) or not path.is_file():
        raise OSError("索引不存在或不是普通文件")
    return sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)


def _has_index(path: Path, sha: str) -> bool:
    try:
        with closing(open_index(path)) as db:
            db.execute("SELECT parent, name, kind, size, data_offset FROM entries LIMIT 0")
            return db.execute("SELECT version, sha256 FROM meta").fetchone() == (INDEX_VERSION, sha)
    except (OSError, sqlite3.Error):
        return False


class _TarInfo(tarfile.TarInfo):
    @classmethod
    def fromtarfile(cls, archive):
        # 默认解析器可能把后续成员的坏文件头当成归档结尾，索引不能只截取前半段。
        try:
            return super().fromtarfile(archive)
        except (tarfile.InvalidHeaderError, tarfile.TruncatedHeaderError) as exc:
            raise tarfile.ReadError(str(exc)) from exc


def _index_entries(db: sqlite3.Connection, source: Path) -> int:
    db.execute("""CREATE TABLE entries (
        parent TEXT, name TEXT, kind TEXT, size INTEGER, data_offset INTEGER,
        PRIMARY KEY(parent, name)
    ) WITHOUT ROWID""")
    previous = ""
    skipped = 0
    with source.open("rb") as stream, tarfile.open(
        fileobj=stream, mode="r:*", encoding="utf-8", errors="backslashreplace", tarinfo=_TarInfo
    ) as archive:
        # 压缩包的 offset_data 指向解压后的数据流，不能用于磁盘定位。
        uncompressed = archive.fileobj is stream
        while (item := archive.next()) is not None:
            archive.members.clear()  # 不在内存中累积整个 TAR 的文件头。
            path = PurePosixPath(item.name)
            if path.is_absolute() or ".." in path.parts:
                skipped += 1
                continue
            if not path.parts:
                continue
            # 很多包只有文件条目，没有显式的父目录条目。
            parts = path.parts if item.isdir() else path.parts[:-1]
            parent = "/".join(parts)
            if parent != previous:
                prefix = ""
                for part in parts:
                    db.execute("INSERT OR IGNORE INTO entries VALUES (?, ?, 'dir', NULL, NULL)",
                               (prefix, part + "/"))
                    prefix = prefix + "/" + part if prefix else part
                previous = parent
            if not item.isdir():
                kind = "file" if item.isfile() else "other"
                if item.issym() or item.islnk():
                    kind = "link"
                offset = None
                if (uncompressed and item.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
                        and item.sparse is None):
                    offset = item.offset_data
                db.execute("INSERT OR REPLACE INTO entries VALUES (?, ?, ?, ?, ?)",
                           (parent, path.name, kind, item.size if item.isfile() else None, offset))
    return skipped


def _index_tar(root: Path, path: Path, info: os.stat_result, sha: str,
               emit: Callable[[str], None], cached_tag: bytes | None = None) -> bytes | None:
    """先写临时文件，完成后再发布。索引失败不改变仓库校验结果。"""
    folder = root / "index"
    target = folder / (sha + ".sqlite3")
    location = path.relative_to(root).as_posix()
    try:
        if is_link(folder):
            raise OSError("索引目录不能是链接")
        # 无变化时只需一次 stat，不必打开每个 SQLite。版本或元数据变化时重新核对。
        try:
            index_info = target.lstat()
        except FileNotFoundError:
            folder.mkdir(exist_ok=True)
        else:
            if _link_stat(index_info) or not stat.S_ISREG(index_info.st_mode):
                raise OSError("索引必须是普通文件")
            tag = _cache_tag(str(INDEX_VERSION), index_info, sha)
            # 已知指纹发生变化时直接重建。仅核对表结构发现不了错位的文件偏移。
            if cached_tag == tag and (index_info.st_ino or _has_index(target, sha)):
                return tag
        emit(f"生成目录索引  {location}")
        if path.resolve(strict=True) != path or not same_tar(info, path.lstat()):
            raise OSError("文件路径已变化，请重新检查")
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            stage = Path(temp) / "index.sqlite3"
            with closing(sqlite3.connect(stage)) as db:
                db.execute("CREATE TABLE meta (version INTEGER, sha256 TEXT)")
                db.execute("INSERT INTO meta VALUES (?, ?)", (INDEX_VERSION, sha))
                skipped = _index_entries(db, path)
                db.commit()
            after = path.lstat()
            if not same_tar(info, after):
                raise OSError("生成索引期间文件已变化，请重新检查")
            stage.replace(target)
        if skipped:
            emit(f"[INDEX_WARNING] {location}  未展示 {skipped} 个绝对路径或含 .. 的条目")
        return _cache_tag(str(INDEX_VERSION), target.lstat(), sha)
    except Exception as exc:
        # 可选索引独立于文件校验。损坏的压缩流可能抛出 EOFError 或各压缩模块的异常。
        emit(f"[INDEX_WARNING] {location}  无法生成目录预览：{type(exc).__name__} {exc}")
        return None


def _find_tars(root: Path, error: ReportError) -> dict[str, os.stat_result]:
    raw = root / "rawdata"
    result = {}

    def inspect(path: Path) -> os.stat_result | None:
        location = path.relative_to(root).as_posix()
        try:
            info = path.lstat()
        except OSError as exc:
            error("RAW_STAT_ERROR", location, f"无法访问路径：{exc}")
            return None
        if _link_stat(info):
            error("RAW_LINK", location, "不允许符号链接、目录联接或其他重解析点")
            return None
        return info

    def children(path: Path) -> list[Path]:
        info = inspect(path)
        if info is None:
            return []
        location = path.relative_to(root).as_posix()
        if not stat.S_ISDIR(info.st_mode):
            error("RAW_DIRECTORY", location, "此处必须是目录")
            return []
        try:
            entries = sorted(path.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            error("RAW_LIST_ERROR", location, f"无法列出目录：{exc}")
            return []
        if not entries:
            if path == raw:
                error("EMPTY_RAWDATA", location, "必须至少包含一个分组目录")
            else:
                error("EMPTY_GROUP", location, "分组目录必须至少包含一个 .tar 文件")
        return entries

    for group in children(raw):
        for path in children(group):
            info = inspect(path)
            if info is None:
                continue
            location = path.relative_to(root).as_posix()
            if not stat.S_ISREG(info.st_mode) or path.suffix != ".tar":
                error("INVALID_TAR", location, "分组下只允许直接存放以小写 .tar 结尾的普通文件")
                continue
            result[path.relative_to(raw).as_posix()] = info
    return result


def _hash_pending(root: Path, tars: dict[str, os.stat_result], names: list[str], jobs: int,
                  emit: Callable[[str], None]) -> dict[str, str | None | OSError]:
    total = sum(tars[name].st_size for name in names)
    done = 0
    started = last = monotonic()
    lock = Lock()
    cancelled = Event()

    def advance(n: int) -> None:
        nonlocal done, last
        if cancelled.is_set():
            raise CancelledError
        with lock:
            done += n
            now = monotonic()
            if now - last >= 2:
                rate = done / (now - started)
                emit(f"SHA-256  {done / total:.1%}  {rate / 2**20:.1f} MiB/s  "
                     f"预计剩余 {(total - done) / rate:.0f} 秒")
                last = now

    def compute(name: str):
        try:
            return _hash_tar(root / "rawdata" / name, tars[name], advance)
        except OSError as exc:
            return exc.with_traceback(None)

    if jobs == 1 or len(names) < 2:
        results = {name: compute(name) for name in names}
    else:
        results = {}
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            # 每批只提交有限数量的 Future，按扫描顺序汇总错误。
            batch = 8 * jobs
            try:
                for i in range(0, len(names), batch):
                    chunk = names[i:i + batch]
                    results.update(zip(chunk, pool.map(compute, chunk)))
            finally:
                # Ctrl+C 时让其他工作线程也在当下的块读取完成后退出。
                cancelled.set()
    if names:
        elapsed = max(1e-6, monotonic() - started)
        emit(f"SHA-256  已读 {done / 2**20:.2f} MiB  {done / 2**20 / elapsed:.1f} MiB/s  "
             f"耗时 {elapsed:.2f} 秒")
    return results


def scan_rawdata(
    root: Path,
    error: ReportError,
    progress: Callable[[str], None] | None = None,
    *,
    verify_hashes: bool = True,
    index_log: Callable[[str], None] | None = None,
    fullcheck: bool = False,
    jobs: int = 1,
    snapshot: Snapshot | None = None,
) -> Inventory:
    tars = _find_tars(root, error)
    if snapshot is not None:
        snapshot.archives = tars
    if not verify_hashes:
        # 仅供 HTTP 服务的只读启动使用，不访问缓存也不生成索引。
        return {name: (info.st_size, None) for name, info in tars.items()}

    emit = progress or (lambda _: None)
    cache_path = root / "index" / "cache.sqlite3"
    old = _load_cache(cache_path, emit)
    if snapshot is not None:
        snapshot.indexes = set()
    pending = []
    for name, info in tars.items():
        tag, sha, _ = old.get(name, (None, None, None))
        if (fullcheck or not info.st_ino or not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha)
                or tag != _cache_tag(name, info, sha)):
            pending.append(name)
    emit(f"TAR 共 {len(tars)} 个，复用 {len(tars) - len(pending)} 个哈希，待计算 {len(pending)} 个")
    hashes = _hash_pending(root, tars, pending, jobs, emit)

    index_started = monotonic()
    result: Inventory = {}
    updated: HashCache = {}
    first_seen: dict[str, str] = {}
    for name, info in tars.items():
        location = "rawdata/" + name
        path = root / location
        sha = hashes[name] if name in hashes else old[name][1]
        if isinstance(sha, OSError):
            error("TAR_READ_ERROR", location, f"读取文件失败：{sha}")
            continue
        index_tag = old[name][2] if name in old and old[name][1] == sha else None
        if sha and sha not in first_seen and index_log is not None:
            index_tag = _index_tar(root, path, info, sha, index_log, index_tag)
            if index_tag is not None and snapshot is not None:
                snapshot.indexes.add(sha)
        # SHA-256 或索引生成期间的换包不能被写回缓存。
        try:
            if sha is None or not same_tar(info, path.lstat()):
                error("TAR_CHANGED", location, "扫描期间文件发生变化，请在写入完成后重新检查")
                continue
        except OSError as exc:
            error("TAR_READ_ERROR", location, f"读取文件失败：{exc}")
            continue
        if sha in first_seen:
            error("DUPLICATE_TAR", location, f"与 {first_seen[sha]} 的 SHA-256 相同，请核对两份文件：{sha}")
        else:
            first_seen[sha] = location
        result[name] = (info.st_size, sha)
        updated[name] = (_cache_tag(name, info, sha), sha, index_tag)
    if old != updated:
        _save_cache(cache_path, updated, emit)
    emit(f"目录索引与缓存  耗时 {monotonic() - index_started:.2f} 秒")
    return result


def _manifest_segment(value: object) -> bool:
    """检查原始路径段，避免路径库自动折叠空段和点号。"""
    return (
        isinstance(value, str)
        and value not in ("", ".", "..")
        and not re.search(r"^[A-Za-z]:|[/\\\x00-\x1f\ud800-\udfff]", value)
    )


def _manifest_tar_path(value: object) -> bool:
    if not isinstance(value, str):
        return False
    folder, _, filename = value.partition("/")
    return (
        _manifest_segment(folder)
        and _manifest_segment(filename)
        and filename.endswith(".tar")
        and len(filename) > 4
    )


def check_manifest(
    file: Path,
    files: Inventory,
    error: ReportError,
    *,
    store: ManifestStore | None = None,
) -> tuple[str, str] | None:
    """核验单份清单，返回可用于跨清单检查的包名和路径。"""
    location = f"manifest/{file.name}"

    def read_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        obj = {}
        for key, value in pairs:
            if key in obj:
                error("DUPLICATE_KEY", location, f"JSON 键 {key!r} 重复，按首次出现的值继续核验")
            else:
                obj[key] = value
        return obj

    def reject_constant(token: str) -> None:
        raise ValueError(f"JSON 不允许使用 {token}")

    def check_fields(obj: dict, expected: tuple[str, ...], where: str) -> None:
        for key in expected:
            if key not in obj:
                error("MISSING_FIELD", where, f"缺少必填字段 {key!r}")
        for key in obj:
            if key not in expected:
                error("UNKNOWN_FIELD", where, f"不允许的字段 {key!r}")

    try:
        source = file.read_bytes()
        data = json.loads(
            source.decode("utf-8-sig"),
            object_pairs_hook=read_object,
            parse_constant=reject_constant,
        )
    except OSError as exc:
        error("MANIFEST_READ_ERROR", location, f"无法读取清单：{exc}")
        return None
    except UnicodeDecodeError:
        error("INVALID_ENCODING", location, "清单必须使用 UTF-8 编码")
        return None
    except (ValueError, RecursionError) as exc:
        error("INVALID_JSON", location, f"无法解析 JSON：{exc}")
        return None

    if not isinstance(data, dict):
        error("INVALID_MANIFEST", location, "清单顶层必须为 JSON 对象")
        return None
    check_fields(data, ("bundle_name", "path", "description", "rawdata_list"), location)

    name = data.get("bundle_name")
    name_ok = _manifest_segment(name)
    if "bundle_name" in data and not name_ok:
        error("INVALID_BUNDLE_NAME", location, "bundle_name 必须是非空的单段名称")
    elif name_ok and name != file.name.removesuffix(".json"):
        error("NAME_MISMATCH", location, f"bundle_name {name!r} 与清单文件名不一致")

    path = data.get("path")
    path_ok = isinstance(path, str) and (path == "" or all(map(_manifest_segment, path.split("/"))))
    if "path" in data and not path_ok:
        error("INVALID_PATH", location, "path 必须是空字符串或以 / 分隔的合法相对路径")
    identity = (name, path) if name_ok and path_ok else None

    description = data.get("description")
    if "description" in data and (
        not isinstance(description, str) or not description.strip()
        or re.search(r"[\x00\ud800-\udfff]", description)
    ):
        error("INVALID_DESCRIPTION", location, "description 必须是非空的 UTF-8 文本，不能含空字符")

    entries = data.get("rawdata_list")
    if not isinstance(entries, list):
        if "rawdata_list" in data:
            error("INVALID_RAWDATA_LIST", location, "rawdata_list 必须是数组")
        return identity

    seen = set()
    for index, entry in enumerate(entries):
        where = f"{location}#rawdata_list[{index}]"
        if not isinstance(entry, dict):
            error("INVALID_ENTRY", where, "条目必须是 JSON 对象")
            continue
        check_fields(entry, ("tar_path", "sha256", "size"), where)
        tar = entry.get("tar_path")
        digest = entry.get("sha256")
        size = entry.get("size")
        digest_ok = isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest)
        size_ok = type(size) is int and size >= 0
        if "sha256" in entry and not digest_ok:
            error("INVALID_SHA256", where, "sha256 必须为 64 位十六进制字符串")
        if "size" in entry and not size_ok:
            error("INVALID_SIZE", where, "size 必须为非负整数，单位为字节")
        if not _manifest_tar_path(tar):
            if "tar_path" in entry:
                error("INVALID_TAR_PATH", where, "tar_path 必须是形如 A/x.tar 的两段相对路径")
            continue
        if tar in seen:
            error("DUPLICATE_REF", where, f"清单内重复引用 {tar!r}")
        seen.add(tar)
        if tar not in files:
            error("MISSING_TAR", where, f"未找到可用的 rawdata/{tar}，请核对路径和扫描结果")
            continue
        actual_size, actual_digest = files[tar]
        if size_ok and size != actual_size:
            error("SIZE_MISMATCH", where, f"{tar} 的 size 为 {size}，实际为 {actual_size} 字节")
        if actual_digest is not None and digest_ok and digest.lower() != actual_digest:
            error("SHA256_MISMATCH", where, f"{tar} 的 sha256 为 {digest}，实际为 {actual_digest}")
    if identity and store is not None:
        store[name] = (data, source)
    return identity


def check_manifests(
    root: Path, files: Inventory, error: ReportError, *, store: ManifestStore | None = None
) -> int:
    folder = root / "manifest"
    try:
        if is_link(folder) or not folder.is_dir():
            error("MANIFEST_DIRECTORY", "manifest", "缺少目录，或该路径不是普通目录")
            return 0
        entries = sorted(folder.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        error("MANIFEST_LIST_ERROR", "manifest", f"无法列出目录：{exc}")
        return 0

    count = 0
    # 先收集所有叶子，再检查父目录。按完整路径段匹配，不依赖遍历顺序。
    leaves: dict[PurePosixPath, str] = {}
    for file in entries:
        location = f"manifest/{file.name}"
        try:
            if is_link(file) or not file.is_file() or file.suffix != ".json":
                error("INVALID_MANIFEST", location, "此处只允许直接存放 .json 普通文件")
                continue
        except OSError as exc:
            error("MANIFEST_READ_ERROR", location, f"无法访问文件：{exc}")
            continue
        count += 1
        bundle = check_manifest(file, files, error, store=store)
        if bundle is None:
            continue
        name, path = bundle
        full = PurePosixPath(path) / name
        if full in leaves:
            error("BUNDLE_CONFLICT", location, f"与 {leaves[full]} 的对外路径 {full} 相同")
        else:
            leaves[full] = location

    for full, location in leaves.items():
        for parent in full.parents:
            if parent in leaves:
                error("BUNDLE_CONFLICT", location,
                      f"对外路径 {full} 位于 {leaves[parent]} 声明的 bundle {parent} 之下")
    return count


def run(root: Path, log: TextIO, *, fullcheck: bool = False, jobs: int = 1,
        snapshot: Snapshot | None = None) -> int:
    root = root.resolve(strict=True)
    started = monotonic()
    errors = 0

    def emit(message: str) -> None:
        line = message.replace("\r", "\\r").replace("\n", "\\n")
        print(line, flush=True)
        print(line, file=log, flush=True)

    def error(code: str, location: str, detail: str) -> None:
        nonlocal errors
        errors += 1
        emit(f"[{code}] {location}  {detail}")

    mode = "完整" if fullcheck else "增量"
    emit(f"{mode}检查开始  {datetime.now():%Y-%m-%d %H:%M:%S}  {root}")
    emit(f"日志  {log.name}")
    files = scan_rawdata(root, error, emit, index_log=emit, fullcheck=fullcheck, jobs=jobs,
                         snapshot=snapshot)
    # 日志中的每行 TAR 记录都可直接用作 rawdata_list 条目。
    for tar, (size, sha) in files.items():
        ref = {"tar_path": tar, "sha256": sha, "size": size}
        print("[TAR]", json.dumps(ref, ensure_ascii=False), file=log)
    log.flush()
    if snapshot is not None:
        snapshot.manifests.clear()
    count = check_manifests(root, files, error, store=snapshot.manifests if snapshot else None)
    result = "检查不通过" if errors else "检查通过"
    emit(f"{result}  已核对 {len(files)} 个 TAR，读取 {count} 份清单，发现 {errors} 个错误，"
         f"耗时 {monotonic() - started:.2f} 秒。")
    return 1 if errors else 0


def run_logged(root: Path, *, fullcheck: bool = False, jobs: int = 1, dest: Path | None = None,
               snapshot: Snapshot | None = None) -> int:
    """检查器与开服共用的检查和日志入口。"""
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"仓库根路径必须是目录：{root}")
    if dest is None:
        if is_link(root / "logs"):
            raise ValueError("默认日志目录不能是链接，请用 --log 指定其他位置")
        dest = root / "logs" / f"check-{datetime.now():%Y%m%d-%H%M%S-%f}.log"
    log_path = dest.resolve()
    # 检查原路径和真实路径，避免把日志追加到数据、缓存或它们的硬链接。
    for path in (dest.absolute(), log_path):
        if any(path.is_relative_to(root / name) for name in ("rawdata", "manifest", "index")):
            raise ValueError("日志不能放在 rawdata、manifest 或 index 内")
    if log_path == Path(__file__).resolve() or is_link(dest):
        raise ValueError("日志路径不能指向检查程序或符号链接")
    if log_path.exists() and (not log_path.is_file() or log_path.stat().st_nlink > 1):
        raise ValueError("日志必须是独立的普通文件")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8", errors="backslashreplace") as log:
        return run(root, log, fullcheck=fullcheck, jobs=jobs, snapshot=snapshot)


def add_jobs_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-j", "--jobs", type=int, choices=range(1, 33), metavar="N", default=1,
                        help="并行计算不同 TAR 的哈希，1 至 32 个工作线程，默认 1")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", nargs="?", type=Path, default=Path(__file__).resolve().parent,
                        help="含 rawdata 和 manifest 的仓库根目录，默认为脚本所在目录")
    parser.add_argument("--log", type=Path, help="指定追加写入的 UTF-8 日志文件，默认在仓库 logs 目录新建")
    parser.add_argument("--fullcheck", action="store_true", help="重算全部 TAR 的 SHA-256，默认复用未变文件的哈希")
    add_jobs_option(parser)
    args = parser.parse_args()
    try:
        return run_logged(args.repo, fullcheck=args.fullcheck, jobs=args.jobs, dest=args.log)
    except ValueError as exc:
        parser.error(str(exc))
    except (OSError, RuntimeError) as exc:
        print(f"[IO_ERROR] 检查未完成，无法访问仓库或日志文件：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    raise SystemExit(main())
