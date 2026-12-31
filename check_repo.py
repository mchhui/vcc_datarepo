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
from contextlib import closing
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, TextIO

ReportError = Callable[[str, str, str], None]
# 相对 rawdata 的路径 -> (字节数, SHA-256)，跨清单复用，不沿用上次运行的结果。
Inventory = dict[str, tuple[int, str | None]]
# Web 服务使用同一次解析得到的清单和原始字节，避免读取另一份更新中的文件。
ManifestStore = dict[str, tuple[dict, bytes]]
INDEX_VERSION = 2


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


def _hash_tar(path: Path, before: os.stat_result) -> str | None:
    def unchanged(info: os.stat_result) -> bool:
        return (
            stat.S_ISREG(info.st_mode)
            and not _link_stat(info)
            and os.path.samestat(before, info)
            and (before.st_size, before.st_mtime_ns) == (info.st_size, info.st_mtime_ns)
        )

    digest = hashlib.sha256()
    size = 0
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not unchanged(os.fstat(stream.fileno())):
            return None
        while chunk := stream.read(4 * 1024 * 1024):
            size += len(chunk)
            if size > before.st_size:
                return None
            digest.update(chunk)
        if size != before.st_size or not unchanged(os.fstat(stream.fileno())):
            return None
    # 同时检查路径，防止扫描中途文件被替换而旧句柄仍可读。
    after = path.lstat()
    if not unchanged(after) or before.st_ctime_ns != after.st_ctime_ns:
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


def _index_entries(db: sqlite3.Connection, source: Path) -> int:
    db.execute("""CREATE TABLE entries (
        parent TEXT, name TEXT, kind TEXT, size INTEGER, data_offset INTEGER,
        PRIMARY KEY(parent, name)
    ) WITHOUT ROWID""")
    previous = ""
    skipped = 0
    with source.open("rb") as stream, tarfile.open(
        fileobj=stream, mode="r:*", encoding="utf-8", errors="backslashreplace"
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
               emit: Callable[[str], None]) -> None:
    """先写临时文件，完成后再发布。索引失败不改变仓库校验结果。"""
    folder = root / "index"
    target = folder / (sha + ".sqlite3")
    location = path.relative_to(root).as_posix()
    try:
        if is_link(folder) or is_link(target):
            raise OSError("索引目录及文件不能是链接")
        folder.mkdir(exist_ok=True)
        if _has_index(target, sha):
            return
        emit(f"生成目录索引  {location}")
        if path.resolve(strict=True) != path:
            raise OSError("文件路径已变化，请重新检查")
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            stage = Path(temp) / "index.sqlite3"
            with closing(sqlite3.connect(stage)) as db:
                db.execute("CREATE TABLE meta (version INTEGER, sha256 TEXT)")
                db.execute("INSERT INTO meta VALUES (?, ?)", (INDEX_VERSION, sha))
                skipped = _index_entries(db, path)
                db.commit()
            after = path.lstat()
            if (not os.path.samestat(info, after) or info.st_mtime_ns != after.st_mtime_ns
                    or info.st_size != after.st_size):
                raise OSError("生成索引期间文件已变化，请重新检查")
            stage.replace(target)
        if skipped:
            emit(f"[INDEX_WARNING] {location}  未展示 {skipped} 个绝对路径或含 .. 的条目")
    except (tarfile.TarError, OSError, sqlite3.Error, ValueError, OverflowError, RecursionError) as exc:
        emit(f"[INDEX_WARNING] {location}  无法生成目录预览：{exc}")


def scan_rawdata(
    root: Path,
    error: ReportError,
    progress: Callable[[str], None] | None = None,
    *,
    verify_hashes: bool = True,
    index_log: Callable[[str], None] | None = None,
) -> Inventory:
    raw = root / "rawdata"
    result: Inventory = {}
    first_seen: dict[str, str] = {}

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
            if not verify_hashes:
                # 仅供服务端快速加载目录。检查器始终走下面的完整哈希校验。
                result[path.relative_to(raw).as_posix()] = (info.st_size, None)
                continue
            if progress is not None:
                progress(location)
            try:
                sha = _hash_tar(path, info)
            except OSError as exc:
                error("TAR_READ_ERROR", location, f"读取文件失败：{exc}")
                continue
            if sha is None:
                error("TAR_CHANGED", location, "扫描期间文件发生变化，请在写入完成后重新检查")
                continue
            if sha in first_seen:
                error("DUPLICATE_TAR", location, f"与 {first_seen[sha]} 的 SHA-256 相同，请核对两份文件：{sha}")
            else:
                first_seen[sha] = location
            result[path.relative_to(raw).as_posix()] = (info.st_size, sha)
            if index_log is not None:
                _index_tar(root, path, info, sha, index_log)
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


def run(root: Path, log: TextIO) -> int:
    errors = 0

    def emit(message: str) -> None:
        line = message.replace("\r", "\\r").replace("\n", "\\n")
        print(line, flush=True)
        print(line, file=log, flush=True)

    def error(code: str, location: str, detail: str) -> None:
        nonlocal errors
        errors += 1
        emit(f"[{code}] {location}  {detail}")

    emit(f"检查开始  {datetime.now():%Y-%m-%d %H:%M:%S}  {root}")
    emit(f"日志  {log.name}")
    files = scan_rawdata(root, error, lambda path: emit(f"计算 SHA-256  {path}"), index_log=emit)
    # 日志中的每行 TAR 记录都可直接用作 rawdata_list 条目。
    for tar, (size, sha) in files.items():
        ref = {"tar_path": tar, "sha256": sha, "size": size}
        print("[TAR]", json.dumps(ref, ensure_ascii=False), file=log)
    log.flush()
    count = check_manifests(root, files, error)
    result = "检查不通过" if errors else "检查通过"
    emit(f"{result}  已计算哈希 {len(files)} 个 TAR，读取 {count} 份清单，发现 {errors} 个错误。")
    return 1 if errors else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path, nargs="?", default=Path(__file__).resolve().parent,
                        help="含 rawdata 和 manifest 的仓库根目录，默认为脚本所在目录")
    parser.add_argument("--log", type=Path, help="指定追加写入的 UTF-8 日志文件，默认在仓库 logs 目录新建")
    args = parser.parse_args()
    try:
        root = args.repo.resolve(strict=True)
        if not root.is_dir():
            parser.error(f"仓库根路径必须是目录：{root}")
        if args.log is None and is_link(root / "logs"):
            parser.error("默认日志目录不能是链接，请用 --log 指定其他位置")
        dest = args.log or root / "logs" / f"check-{datetime.now():%Y%m%d-%H%M%S-%f}.log"
        log_path = dest.resolve()
        # 检查原路径和真实路径，避免把日志追加到仓库文件或它们的硬链接。
        for path in (dest.absolute(), log_path):
            if any(path.is_relative_to(root / name) for name in ("rawdata", "manifest")):
                parser.error("日志不能放在 rawdata 或 manifest 内")
        if log_path == Path(__file__).resolve() or is_link(dest):
            parser.error("日志路径不能指向检查程序或符号链接")
        if log_path.exists() and (not log_path.is_file() or log_path.stat().st_nlink > 1):
            parser.error("日志必须是独立的普通文件")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", errors="backslashreplace") as log:
            return run(root, log)
    except (OSError, RuntimeError) as exc:
        print(f"[IO_ERROR] 检查未完成，无法访问仓库或日志文件：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    raise SystemExit(main())
