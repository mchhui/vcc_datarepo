"""DataRepo 只读 HTTP 服务。提供资源目录、清单、TAR 和纯文本文档。"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, quote, unquote

import check_repo


HERE = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Entry:
    url: str
    size: int | None = None
    inside: str = ""


def folder_url(path: str) -> str:
    return "/" if path == "/" else "/browse" + path


def size_text(size: int | None) -> str:
    if size is None:
        return ""
    value = size
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        if value < 1024:
            break
        value /= 1024
    return f'<span title="{size:,} 字节">{round(value, 2):g}&nbsp;{unit}</span>'


def label(text: str) -> str:
    # 长文件名和路径可折行，复制时保留原文。
    return "<wbr>".join(escape(text[i:i+16]) for i in range(0, len(text), 16))


def row(name: str, entry: Entry) -> str:
    url = quote(entry.url)
    download = " download" if entry.url.startswith("/manifest/") or entry.url == "/index.json" else ""
    action = ""
    if entry.inside:
        action = f'　<small><a href="{quote(entry.inside)}">浏览</a></small>'
    elif entry.url.lower().endswith(".json"):
        action = f'　<small><a href="{url}" data-copy>复制链接</a></small>'
    return (f'<tr><td><a href="{url}"{download}>{label(name)}</a>{action}</td>'
            f'<td align="right">{size_text(entry.size)}</td></tr>')


class DirectoryIndex:
    """只索引虚拟路径，目录以 / 开始和结尾。"""

    def __init__(self):
        self.template = Template((HERE / "index.html").read_text(encoding="utf-8"))
        self.folders: dict[str, dict[str, Entry]] = {"/": {}}
        self.inside: dict[str, tuple[str, str, Archive]] = {}

    def add(self, manifest: dict, length: int, archives: dict[str, Archive]):
        parent = "/"
        parts = manifest["path"].split("/") if manifest["path"] else []
        for part in parts:
            folder = parent + part + "/"
            self.folders[parent][part + "/"] = Entry(folder_url(folder))
            self.folders.setdefault(folder, {})
            parent = folder

        name = manifest["bundle_name"]
        items = manifest["rawdata_list"]
        folder = parent + name + "/"
        self.folders[parent][name + "/"] = Entry(folder_url(folder), sum(x["size"] for x in items))
        filename = name + ".json"
        files = {filename: Entry("/manifest/" + filename, length)}
        counts = Counter(item["tar_path"].split("/")[1] for item in items)
        for item in items:
            tar = item["tar_path"]
            base = tar.split("/")[1]
            display = tar if counts[base] > 1 else base
            url = "/rawdata/" + tar
            archive = archives[url]
            inside = ""
            if archive.index_info is not None:
                inside = f"/inside/{name}/{item['sha256'].lower()}/"
                self.inside[inside] = (folder, display, archive)
            files[display] = Entry(url, item["size"], inside)
        self.folders[folder] = files

    def search(self, query: str):
        term = query.casefold()
        for parent, entries in self.folders.items():
            for name, entry in entries.items():
                text = parent + name if "/" in term else name
                if term in text.casefold():
                    yield parent + name, entry
                elif entry.url.startswith("/rawdata/"):
                    tar = entry.url.removeprefix("/rawdata/")
                    if term in tar.casefold() and term not in parent.casefold():
                        yield parent + tar, entry

    def render(self, path: str, query: str) -> bytes:
        rows = []
        if query or path != "/":
            parent = "/" if query else path[:-1].rpartition("/")[0] + "/"
            rows.append(row("../", Entry(folder_url(parent))))
        entries = self.search(query) if query else self.folders[path].items()
        entries = sorted(entries, key=lambda pair: (not pair[0].endswith("/"), pair[0].casefold()))
        rows.extend(row(name, entry) for name, entry in entries)
        if not entries:
            message = "无匹配结果" if query else "空目录"
            rows.append(f'<tr><td colspan="2">{message}</td></tr>')
        return self.page(path, query, rows)

    def page(self, path: str, query: str, rows: list[str]) -> bytes:
        return self.template.substitute(
            title=escape(query or path), heading="搜索结果" if query else label(path),
            query=escape(query), rows="\n".join(rows),
        ).encode()

    def resolve_inside(self, path: str, page: int) -> bytes | Download | None:
        # 先按已发布的包名和哈希查表。内部路径只作为 SQL 参数，绝不拼成磁盘路径。
        parts = path.split("/", 4)
        if len(parts) != 5:
            return None
        prefix = "/".join(parts[:4]) + "/"
        if prefix not in self.inside:
            return None
        folder, display, archive = self.inside[prefix]
        parent, _, filename = parts[4].rpartition("/")
        if (parts[4].startswith("/") or filename in (".", "..")
                or (parent and any(p in ("", ".", "..") for p in parent.split("/")))):
            return None
        now = archive.path.lstat()
        if (not check_repo.same_tar(archive.info, now) or archive.index_info is None
                or not check_repo.same_tar(archive.index_info, archive.index_path.lstat())):
            raise OSError("文件已变化")
        limit = 200
        up = folder_url(folder)
        with closing(check_repo.open_index(archive.index_path)) as db:
            meta = db.execute("SELECT version, sha256 FROM meta").fetchone()
            if not meta or meta[1] != parts[3] or meta[0] not in (1, check_repo.INDEX_VERSION):
                raise OSError("索引不匹配")
            # 快速启动仍能浏览旧索引。完整检查后才有单文件偏移量。
            has_offsets = meta[0] == check_repo.INDEX_VERSION
            if filename:
                if not has_offsets:
                    return None
                record = db.execute(
                    "SELECT data_offset, size FROM entries WHERE parent=? AND name=? "
                    "AND kind='file' AND data_offset IS NOT NULL", (parent, filename)
                ).fetchone()
                if not record:
                    return None
                offset, size = record
                if (type(offset) is not int or type(size) is not int or offset < 512
                        or offset % 512 or size < 0 or offset + size > now.st_size):
                    raise OSError("索引中的文件范围无效")
                return Download(archive, filename, offset, size)
            if parent:
                prev, _, name = parent.rpartition("/")
                up = prefix + (prev + "/" if prev else "")
                if not db.execute("SELECT 1 FROM entries WHERE parent=? AND name=? AND kind='dir'",
                                  (prev, name + "/")).fetchone():
                    return None
            offset_column = "data_offset" if has_offsets else "NULL"
            entries = db.execute(f"SELECT name, kind, size, {offset_column} FROM entries WHERE parent=? "
                                 "ORDER BY name LIMIT ? OFFSET ?",
                                 (parent, limit + 1, (page - 1) * limit)).fetchall()
        if not entries and page > 1:
            return None
        rows = [row("../", Entry(up))]
        for name, kind, size, offset in entries[:limit]:
            if kind == "dir":
                rows.append(row(name, Entry(path + name)))
            elif kind == "file" and offset is not None:
                rows.append(row(name, Entry(path + name, size)))
            else:
                value = size_text(size) if kind == "file" else ("链接" if kind == "link" else "其他")
                rows.append(f'<tr><td>{label(name)}</td><td align="right">{value}</td></tr>')
        if not entries:
            rows.append('<tr><td colspan="2">空目录</td></tr>')
        back = f'<a href="?page={page - 1}">上一页</a>' if page > 1 else ""
        more = f'<a href="?page={page + 1}">下一页</a>' if len(entries) > limit else ""
        if back or more:
            rows.append(f'<tr><td>{back}</td><td align="right">{more}</td></tr>')
        return self.page(folder + display + "/" + parts[4], "", rows)


@dataclass(frozen=True)
class Archive:
    path: Path
    info: os.stat_result
    etag: str
    index_path: Path
    index_info: os.stat_result | None


@dataclass(frozen=True)
class Download:
    archive: Archive
    name: str
    offset: int
    size: int


class Catalog:
    """加载一次只读快照。URL 仅用于查表，不接受任意磁盘路径。"""

    def __init__(self, root: Path, verify: bool, *, check: bool = False, jobs: int = 1):
        snapshot = check_repo.Snapshot()
        bundles = snapshot.manifests
        if verify or check:
            if check_repo.run_logged(root, fullcheck=verify, jobs=jobs, snapshot=snapshot):
                raise ValueError("仓库检查不通过，详见检查日志")
        else:
            errors = []

            def report(code, location, detail):
                errors.append(f"[{code}] {location}  {detail}")

            files = check_repo.scan_rawdata(root, report, verify_hashes=False, snapshot=snapshot)
            check_repo.check_manifests(root, files, report, store=bundles)
            if errors:
                raise ValueError("\n".join(errors))

        self.index = DirectoryIndex()
        self.api = json.dumps([m for m, _ in bundles.values()], ensure_ascii=False).encode()
        self.overview = "\n\n".join(m["description"] for m, _ in bundles.values()).encode()
        listing = []
        self.manifests = {}
        self.archives: dict[str, Archive] = {}
        for name, (manifest, source) in bundles.items():
            manifest_url = f"/manifest/{name}.json"
            self.manifests[manifest_url] = source
            listing.append({"bundle_name": name, "path": manifest["path"],
                            "manifest_url": quote(manifest_url)})
            for item in manifest["rawdata_list"]:
                url = "/rawdata/" + item["tar_path"]
                if url in self.archives:
                    if self.archives[url].etag != self._tag(item):
                        raise ValueError(f"多份清单为 {url} 声明了不同的 SHA-256")
                    continue
                path = root / "rawdata" / item["tar_path"]
                info = path.stat()
                if (not check_repo.same_tar(snapshot.archives[item["tar_path"]], info)
                        or info.st_size != item["size"] or path.resolve(strict=True) != path):
                    raise ValueError(f"加载期间文件已变化：{path}")
                sha = item["sha256"].lower()
                index_path = root / "index" / (sha + ".sqlite3")
                index_info = None
                if snapshot.indexes is None or sha in snapshot.indexes:
                    try:
                        if index_path.is_file() and not check_repo.is_link(index_path):
                            index_info = index_path.lstat()
                    except OSError:
                        pass  # 索引不可用时仍提供 TAR 下载。
                self.archives[url] = Archive(path, info, self._tag(item), index_path, index_info)
            self.index.add(manifest, len(source), self.archives)
        # 根目录中的总清单由当前快照生成，无需管理员维护第二份文件。
        self.listing = json.dumps(listing, ensure_ascii=False, indent=2).encode()
        self.index.folders["/"]["index.json"] = Entry("/index.json", len(self.listing))

    @staticmethod
    def _tag(item: dict) -> str:
        return '"' + item["sha256"].lower() + '"'


def byte_range(header: str, size: int) -> tuple[int, int]:
    """单段 bytes Range 转为左闭右开区间，支持 N-M、N- 和 -N。"""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip(), re.ASCII | re.IGNORECASE)
    if not match:
        raise ValueError
    first, last = match.groups()
    if first:
        start = int(first)
        stop = min(int(last) + 1, size) if last else size
    else:
        start, stop = max(0, size - int(last)), size
    if start >= stop:
        raise ValueError
    return start, stop


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DataRepo/1"
    timeout = 30

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self.route()
        except (ConnectionError, TimeoutError):
            # 下载器取消任务或暂停分片下载。
            self.close_connection = True

    def route(self):
        catalog = self.server.catalog
        try:
            raw_path, _, query = self.path.partition("?")
            path = unquote(raw_path, errors="strict")
        except UnicodeError:
            return self.send_error(400)
        if path in ("/", "/index.html") or path.startswith("/browse/"):
            folder = path.removeprefix("/browse") if path.startswith("/browse/") else "/"
            if not folder.endswith("/"):
                folder += "/"
            if folder not in catalog.index.folders:
                return self.send_error(HTTPStatus.NOT_FOUND)
            params = parse_qs(query)
            term = params.get("q", [""])[0].strip()
            return self.reply(catalog.index.render(folder, term), "text/html; charset=utf-8")
        if path.startswith("/inside/"):
            page = parse_qs(query).get("page", ["1"])[0]
            if not re.fullmatch(r"[1-9][0-9]{0,8}", page):
                return self.send_error(HTTPStatus.BAD_REQUEST)
            try:
                body = catalog.index.resolve_inside(path, int(page))
            except (OSError, sqlite3.Error):
                return self.send_error(409, "Index unavailable. Run check_repo.py and restart.")
            if body is None:
                return self.send_error(HTTPStatus.NOT_FOUND)
            if isinstance(body, Download):
                return self.send_download(body)
            return self.reply(body, "text/html; charset=utf-8")
        if path == "/index.json":
            return self.reply(catalog.listing, "application/json")
        if path == "/api/bundles":
            return self.reply(catalog.api, "application/json")
        if path == "/overview.txt":
            return self.reply(catalog.overview, "text/plain; charset=utf-8")
        if path in ("/readme.txt", "/client.py"):
            source = HERE / path[1:]
            try:
                if check_repo.is_link(source) or not source.is_file():
                    return self.send_error(HTTPStatus.NOT_FOUND)
                data = source.read_bytes()
            except OSError:
                return self.send_error(HTTPStatus.NOT_FOUND)
            return self.reply(data, "text/plain; charset=utf-8")
        if path in catalog.manifests:
            return self.reply(catalog.manifests[path], "application/json")
        if path in catalog.archives:
            archive = catalog.archives[path]
            return self.send_download(Download(archive, archive.path.name, 0, archive.info.st_size))
        self.send_error(HTTPStatus.NOT_FOUND)

    def reply(self, data: bytes, content_type: str):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_download(self, download: Download):
        archive = download.archive
        try:
            if archive.path.resolve(strict=True) != archive.path:
                return self.send_error(409, "File changed; reload the repository")
            stream = archive.path.open("rb")
        except (OSError, RuntimeError):
            return self.send_error(409, "File unavailable; reload the repository")

        with stream:
            now = os.fstat(stream.fileno())
            if not check_repo.same_tar(archive.info, now, by_fd=True):
                return self.send_error(409, "File changed; reload the repository")

            # 所有 HTTP 长度、范围和 ETag 都针对实际下载的文件。
            size = download.size
            etag = archive.etag
            content_type = "application/x-tar"
            if download.offset:
                etag = f'{archive.etag[:-1]}-{download.offset}-{size}"'
                content_type = "application/octet-stream"
            start, stop = 0, size
            partial = (self.command == "GET" and "Range" in self.headers
                       and self.headers.get("If-Range", etag) == etag)
            if partial:
                try:
                    start, stop = byte_range(self.headers["Range"], size)
                except ValueError:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

            self.send_response(206 if partial else 200)
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{stop - 1}/{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(stop - start))
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''" + quote(download.name, safe=""))
            self.end_headers()
            if self.command == "HEAD" or stop == start:
                return

            # 文件始终以有界内存发送，Linux 可直接使用系统的 sendfile。
            disk_start = download.offset + start
            try:
                if hasattr(os, "sendfile"):
                    sent = self.connection.sendfile(stream, offset=disk_start, count=stop - start)
                    if sent != stop - start:
                        self.close_connection = True
                else:
                    stream.seek(disk_start)
                    remaining = stop - start
                    while remaining:
                        block = stream.read(min(remaining, 512 * 1024))
                        if not block:
                            self.close_connection = True
                            break
                        self.wfile.write(block)
                        remaining -= len(block)
            except OSError:
                self.close_connection = True


class RepoServer(ThreadingHTTPServer):
    request_queue_size = 64

    def __init__(self, address, catalog: Catalog):
        self.catalog = catalog
        super().__init__(address, Handler)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", nargs="?", type=Path, default=HERE, help="仓库根目录，默认脚本所在目录")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅本机")
    parser.add_argument("--port", type=int, default=8765, help="HTTP 端口，默认 8765")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="启动前增量检查并生成缺少的目录索引")
    mode.add_argument("--verify", action="store_true", help="启动前完整检查，重算所有 TAR 的 SHA-256")
    check_repo.add_jobs_option(parser)
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("端口必须在 0 到 65535 之间")
    if args.jobs != 1 and not (args.check or args.verify):
        parser.error("-j 需配合 --check 或 --verify 使用")
    try:
        root = args.repo.resolve(strict=True)
        catalog = Catalog(root, args.verify, check=args.check, jobs=args.jobs)
        with RepoServer((args.host, args.port), catalog) as server:
            host, port = server.server_address
            print(f"DataRepo  http://{host}:{port}/  {root}", flush=True)
            status = "完整检查通过" if args.verify else "增量检查通过" if args.check else "快速加载，未重算 SHA-256"
            print(f"{len(catalog.manifests)} 个资源包，{len(catalog.archives)} 个 TAR。"
                  f"{status}。按 Ctrl+C 停止。", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        print("已停止。")
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"启动失败\n{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    for output in (sys.stdout, sys.stderr):
        output.reconfigure(encoding="utf-8", errors="backslashreplace")
    raise SystemExit(main())
