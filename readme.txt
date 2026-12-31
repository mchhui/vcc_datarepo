下载一个资源包

只需 Python 3.10 或更高版本。在网页中点“轻量客户端”，再点旁边出现的
“下载”，将 client.py 保存到仓库外的工作目录。也可以用下面的 curl 命令
保存脚本。Windows 可将 curl 换成 curl.exe。只从可信服务获取并运行脚本。

进入资源包，点 JSON 旁的“复制链接”，将下面示例中的清单地址换成它。

    curl -fO http://127.0.0.1:8765/client.py
    python client.py get http://127.0.0.1:8765/manifest/toy-shapes.json -o data

终端最后一行是可以直接使用的目录。示例为 data/toy-shapes。
-o 传父目录，默认当前目录。中断后重新执行原命令即可续传。

    python client.py list http://127.0.0.1:8765/
    python client.py info http://127.0.0.1:8765/manifest/toy-shapes.json

list 列出包名和清单链接。info 只查看清单，两者都不下载 TAR。
训练脚本可以直接导入同一份 client.py。

    from client import fetch
    root = fetch("http://127.0.0.1:8765/manifest/toy-shapes.json", "data")
    print(root / "labels.csv")

fetch 返回 pathlib.Path。默认不打印，可用 progress=print 查看进度。
list_bundles(站点地址) 返回带完整清单链接的列表，info(清单链接) 返回字典。
失败抛出 DataRepoError，异常的 code 属性是错误类别。


客户端选项

    -j 2          限制下载并发数，范围 1 到 16，默认最多 4 路
    --keep        保留原始 TAR，同时解包
    --no-extract  仅保存 TAR
    --json        供脚本和 Agent 使用，三个命令均支持

对应 fetch 的关键字参数为 jobs=2、keep=True、extract=False。
保留的归档按原分组存放在父目录下的 <包名>.tars 文件夹内。
先只下载后再运行普通 get，会复用本地归档，解包前重新核对 SHA-256。

默认最多使用 4 个下载连接，优先同时下载不同 TAR。有空余连接且剩余
至少 64 MiB 时，大文件会按 8 MiB 分段下载。分段按顺序写盘和计算
SHA-256。服务器不支持分段时自动改用普通下载。-j 1 强制单连接。

多个 TAR 按清单顺序解包，同时继续下载后面的 TAR。只有一个 TAR 时，
从头分段下载的未压缩 USTAR 或 PAX 包会边下边解到暂存目录。续传和
压缩包先核对完整摘要再解包。所有结果都要等整包校验成功才会发布。
请为所有 TAR 和解包结果之和预留空间。下载中断后保留连续的文件前缀，
重跑会重新读取已有数据计算摘要，从断点继续下载。若断点续传后的 SHA-256
不匹配，会丢弃该 TAR 并从头自动重试一次。强制退出后，同一任务
重跑时会清理上次未完成的暂存解包目录，已下载的分段可以继续使用。

每个包只有一个输出目录。合并全部 TAR 后，若顶层只有一个与包
完全同名的目录，直接将它作为输出目录。例如两份 TAR 分别包含
toy-shapes/points/ 和 toy-shapes/labels.csv，最终得到
data/toy-shapes/points/ 和 data/toy-shapes/labels.csv。
若其中另有顶层说明文件，会保留说明文件和整个 toy-shapes/ 子目录。
不同名目录、内部同名嵌套均原样保留。清单的 path 只决定网页位置。

解包仅创建普通文件和目录。遇到越界路径、链接、稀疏文件或同名文件
冲突会停止，不覆盖已有内容。需要自行处理原始归档时可用 --no-extract。
同一父目录下同一包同时只允许一个任务。遇到版本或目录冲突，换一个
-o 父目录，或自行移走旧目录后重试。

每次都会读取清单。相同版本完成后再运行，按完成记录复用目录，
不会逐个核对已解包文件。保留的 TAR 会核对是否存在及文件大小。
请把训练输出放在数据目录以外。增删顶层条目可能使完成记录失效，
修改下层文件则可能不会被发现。要重新下载，换用空的父目录即可。
.datarepo 存放断点、完成记录和锁文件。清理它会丢失断点和完成记录，
已有数据目录不会被自动接管。

普通命令的进度写到标准错误。加 --json 后，标准输出为一个 JSON 对象。
成功时 ok 为 true。get 的 path 是结果绝对路径，cached 表示直接复用
已完成的结果，verified 表示本次核对过 TAR 的 SHA-256。失败时
ok 为 false，并提供 code 和 message。退出码 0 成功，1 运行失败，
2 用法错误，130 表示收到 Ctrl+C。


启动与更新

在项目目录运行，使用 Python 3.10 或更高版本，无需安装依赖。

    python serve_repo.py --check

打开 http://127.0.0.1:8765/ 。按 Ctrl+C 停止服务。
要更新 TAR 或清单，先停止服务，改好后重新运行上面的命令。
只改 readme.txt 或 client.py 时，再点一次对应按钮即可读取新内容。

    python serve_repo.py --check --port 9000
    python serve_repo.py --verify
    python serve_repo.py

日常推荐 --check，启动前执行增量检查。首次自动计算全部 TAR 的哈希。
--verify 强制重算每个 TAR 的 SHA-256。两种模式都生成缺少的目录索引，
检查通过后直接使用这次检查的结果开服，无需再单独跑一次检查脚本。
不带这两个选项时只读加载，核对目录、清单、引用和大小，跳过哈希与
重复内容检查，也不会生成缺少的索引。适用于已检查的只读仓库。

默认只监听本机。--host 可指定监听地址。服务没有登录、权限分级或
TLS，限本机或隔离的可信内网使用。


发布资源

1. 在 rawdata 下创建分组，把 TAR 放进分组。
2. 运行 python check_repo.py，打开控制台提示的日志。
   每行 [TAR] 后面的 JSON 对象可以直接放进 rawdata_list 数组。
3. 在 manifest 下新建与包名同名的 JSON 清单。
4. 运行 python serve_repo.py --check，检查通过后会自动启动。

推荐使用未压缩的 PAX 格式 TAR，文件名和路径使用 UTF-8，便于跨平台
浏览中文目录。这是打包建议，检查器不强制要求 PAX 或 UTF-8。

示例目录

    rawdata/toy-shapes/points.tar
    rawdata/toy-shapes/labels.tar
    manifest/toy-shapes.json

示例清单

{
  "bundle_name": "toy-shapes",
  "path": "datasets/点云",
  "description": "toy-shapes\n120 个合成点云，包含球面、立方体表面和圆环面。每个点云有 512 个点，训练集 96 个，验证集 24 个。\n\n将 points.tar 和 labels.tar 解压到同一目录即可使用。",
  "rawdata_list": [
    {
      "tar_path": "toy-shapes/points.tar",
      "sha256": "7aaaabb32406acf4a0e014446243e4f59f67be416a2c7439d08689d61d0a2627",
      "size": 1853440
    },
    {
      "tar_path": "toy-shapes/labels.tar",
      "sha256": "bc0ec2cfeaf2bcecb963c877b9d83d53d231170ecc03f93a7bc11b7216bf68b8",
      "size": 10240
    }
  ]
}

检查规则

rawdata 至少有一个分组。分组里只允许直接放普通 .tar 文件，
不能有空目录、下级目录、符号链接或目录联接。检查器不解包。
仓库内任意两个 TAR 的 SHA-256 相同都会报错。相同文件保留一份即可，
多份清单可引用同一个 TAR。未被引用的 TAR 不对外发布。

manifest 可以为空，只允许直接放普通 .json 文件。清单使用 UTF-8，
可带 BOM。字段和类型按示例填写，不接受缺字段、重复键、额外字段
或非标准 JSON 常量。名称和路径区分大小写。路径用 / 分段，不能有
空段、点号段、盘符、反斜杠或控制字符。

bundle_name 必须等于清单文件名去掉最后的 .json。
path 是虚拟父目录，空字符串表示根目录。多个资源包可以共用父目录。
包目录是叶子。若已有 a/b/c 这个包，其他包的 path 可以是 a/b，
不能是 a/b/c 或 a/b/c/sub。

description 是必填的非空纯文本字符串。建议首行写包名，用 \n 换行。
大纲按清单文件名排序，逐份拼接自述，中间空一行。
自述不做标记解析，也不会自动添加包名。

rawdata_list 是数组，可以为空。单份清单内不能重复引用同一路径。
tar_path 格式为 分组/文件.tar，相对于 rawdata。
sha256 是 64 位十六进制字符串，字母大小写均可。
size 是以字节为单位的非负整数。两者均须与实际文件一致。


单独检查

    python check_repo.py
    python check_repo.py --fullcheck
    python check_repo.py --fullcheck -j 4
    python check_repo.py "E:\datarepo" --log ".\check.log"

默认检查脚本所在目录。每次都核对目录结构、清单、引用、大小、摘要和
重复内容。增量检查会按路径、设备、文件标识、大小和时间戳复用上次
实测的 SHA-256。新增、变化或没有可靠缓存的文件会重新读取。
缓存位于 index/cache.sqlite3，停服后可删除。删除后下次检查会重算
全部摘要、重建目录索引。索引文件属性发生变化时只重建对应的那份。
原位改写后若文件属性都没变，增量检查可能漏检。怀疑数据损坏、
从备份恢复或需要全面复核时，用 --fullcheck 逐字节重算所有 TAR 的摘要。

-j 控制并行计算哈希的 TAR 数量，可选 1 到 32，默认 1。机械硬盘建议
保持默认值，SSD 可试 2 或 4。开服时可与 --check 或 --verify 一起使用。
错误同时写入控制台和日志，清单条目序号从 0 开始。
默认在 logs 下新建 UTF-8 日志。--log 指定追加写入的日志文件，
日志应放在 rawdata、manifest 和 index 以外。

退出码 0 表示通过，1 表示检查发现错误，2 表示检查未能完成。


包内目录索引

单独检查或带 --check、--verify 开服时，程序会在仓库的
index 目录下生成 <SHA-256>.sqlite3，每个 TAR 一份。首次建立时另读
归档目录信息，不解包到磁盘。多个清单引用同一个 TAR 时共用索引。
使用 Python 自带的 SQLite，无需启动数据库服务。

索引记录路径、类型、大小，以及可直接下载的文件在 TAR 中的起始偏移。
不保存文件内容。首次检查会重建旧版索引。只读启动仍可使用旧索引
浏览目录。符号链接和硬链接只标记为链接，不跟随。绝对路径和含 .. 的
条目不展示。相同路径的文件显示最后一条。同一目录每页最多显示 200 项。

出现 [INDEX_WARNING] 时查看检查日志。无法生成索引的包仍可下载。
服务运行期间请勿编辑、移动或替换 TAR、索引文件。修改后要重新检查并开服。
需要重建时，停服后删除对应的索引文件，再运行 python check_repo.py。
替换 TAR 后，旧索引不会自动删除。


浏览与下载

点目录进入，点 ../ 返回上级。输入关键词后按回车搜索全库。
资源包大小是其中 TAR 的总大小。同一包中 TAR 重名时显示分组名。
点 JSON 文件名下载，点旁边的“复制链接”复制当前站点的完整下载地址。
根目录的 index.json 是服务启动时自动生成的总清单，不需要手工维护。
每项包含包名 bundle_name、虚拟父目录 path 和清单地址 manifest_url。
manifest_url 从站点根目录开始，例如 /manifest/toy-shapes.json。
只需部分资源时可先取总清单，再按地址读取所需清单。

点 TAR 名称下载整个包，点旁边的“浏览”查看包内目录和文件大小。
进入目录后，点文件名即可单独下载，也可以右键复制下载链接。
单文件下载适用于未压缩 TAR 中的普通文件。压缩包内的文件、稀疏文件、
链接和其他特殊条目仅供浏览。搜索框始终搜索仓库目录、包名和归档名。
建议下载到仓库之外。续传前先确认清单中对应 TAR 的 SHA-256 未变。

    curl.exe -f -C - -O http://127.0.0.1:8765/rawdata/toy-shapes/points.tar
    curl.exe -f -C - -O http://127.0.0.1:8765/rawdata/toy-shapes/labels.tar

浏览、搜索、下载无需 JavaScript。复制链接、三个文本按钮和旧版书签跳转使用
JavaScript。双击本地 index.html 会打开本机默认端口。

HTTP 只读地址，支持 GET 和 HEAD

    /                              根目录
    /?q=points.tar                 全库搜索
    /index.json                    总清单，列出各资源包及其清单地址
    /browse/datasets/点云/toy-shapes/   示例包
    /inside/<包名>/<SHA-256>/       TAR 内部根目录，可接子目录和 ?page=2
    /inside/<包名>/<SHA-256>/<文件路径>   下载包内文件，路径末尾不加 /
    /api/bundles                   所有已发布清单组成的 JSON 数组
    /manifest/toy-shapes.json      原始清单
    /rawdata/toy-shapes/points.tar 支持单段 Range 和基于 ETag 的 If-Range
    /overview.txt                  全部自述
    /readme.txt                    本文档
    /client.py                     单文件 Python 下载器，可直接保存使用

上面两个 /inside/ 地址中的 SHA-256 都是整个 TAR 的哈希值。
单文件下载支持断点续传。Range 的起点 0 对应单个文件的第一个字节。

readme.txt 和 client.py 使用项目目录中的 UTF-8 纯文本，任何能访问
服务的人都可以读取。不要在其中存放密码或其他私密信息。
