# 本地 OCI 镜像发布台

一个用于本地（单机 / 内网）发布多架构镜像的 Flask 服务：发布员选中按版本号与架构命名的 OCI 布局产物，服务逐层核对摘要，两种架构到齐后自动把共用标签指向该版本。

amd64 与 arm64 各自独立构建、各自上传，但**发布时共用一个标签**（默认 `latest`）。发布产物是一个嵌套 OCI 索引（一个 tag → 一个 index → 两个单架构 manifest）。

## 功能一览

| 需求 | 实现 |
| --- | --- |
| 读写本地 OCI 镜像布局 | `app/oci.py` 校验、`app/store.py` 落盘为 `oci-layout` + `blobs/sha256/*` + `index.json` |
| 未压缩 tar 就地读取、免整份解包 | `app/layout.py` 按块读 tar 成员；只留存核验通过的字节，不产生完整解包副本 |
| 发布员选择带数字版号与架构的本地产物 | 首页列出 `artifact_dir` 下的目录/归档，解析 `<名称>-<版号>-<架构>` |
| 核对清单、配置、各层摘要 | 逐对象校验 size + digest；JSON 重复键、非法 descriptor、架构不一致均报错 |
| 指出缺失或损坏的对象 | 版本详情页列出每个对象的 `missing / size_mismatch / digest_mismatch / unreadable / invalid_descriptor` |
| 同版每个架构只取首份核验通过产物 | 先到先得，后续同版同架构的产物记为 `duplicate` 并丢弃 |
| 两种架构到齐自动发布 | `ReleaseManager.maybe_publish` / 后台 `Reconciler` |
| 某版核验慢或失败不影响其他已齐版本 | 版本之间状态隔离；后台线程独立发布，失败只记录在本版 |
| 标签只向更高版切换 | 数字版号比较（`1.10 > 1.9`，`2.0 == 2.0.0`），拒绝回退 |
| 写入失败沿用现行标签 | `index.json` 通过「临时文件 + fsync + rename」原子替换；失败时旧标签原样可用 |
| 重提该版已核验产物可重试发布 | 重复提交会触发 `retry`，或点击版本页「重试发布」按钮 |
| 网页标出各版缺的架构 | 首页每行显示 `amd64 ✓` / `arm64 缺失` 与「缺 arm64」 |
| 下载现行标签指向的镜像索引 | `/tags/<tag>/index.json`，另有 `/exports/current.oci` 下载可离线导入的完整布局 tar |

## 快速开始（docker compose）

```bash
cd release-portal
mkdir -p artifacts
# 把本地产物放进来，例如：
#   artifacts/app-1.4.2-amd64/       （OCI layout 目录）
#   artifacts/app-1.4.2-arm64.tar    （或打包成 tar / tar.gz / zip）
docker compose up --build
```

打开 <http://localhost:8080>，勾选两个架构的产物，点「核验并提交」。arm64 到齐时页面提示“已发布 1.4.2”。

`docker-compose.yml` 里 `./artifacts` 以只读方式挂载到容器的 `/artifacts`；`/data` 是持久卷，存放对象库、状态与已核验产物。可用 `RELEASE_TAG` 改标签，`RELEASE_ARCHES` 改需要的架构集合（默认 `amd64,arm64`）。

## 本地产物命名约定

服务从文件名/目录名解析出版号与架构：

```
<任意前缀>-<数字版号>-<架构>[.tar|.tar.gz|.tgz|.tar.xz|.zip|.oci]
```

- 版号必须纯数字，可带内部点号：`1.4.2`、`2026.11`；单个前导 `v` 会被忽略。
- 架构支持 `amd64` / `x86_64` / `x86-64` 与 `arm64` / `aarch64`，统一归一为 OCI 的 `amd64` / `arm64`。
- 同名 token 只会被认作一次：`web-9.2-x86_64` 的版号是 `9.2`（不会把 `64` 当版号）。
- 文件名标注的架构必须与产物内 config/manifest 的架构一致，否则拒绝。
- 服务拒绝在单个产物中塞入多个架构的索引（每个架构应单独构建）。
- 本地产物可以直接选未压缩的 `.tar`/`.oci`（tar 内可带一层顶层目录），服务按块就地读取，不会为整份镜像再写一份解包副本。

产物内容就是一个标准 OCI image layout：

```
app-1.4.2-amd64/
  oci-layout          {"imageLayoutVersion":"1.0.0"}
  index.json          schemaVersion 2
  blobs/sha256/<hex>  manifest / config / layers
```

## 发布语义

1. **核验**：检查 `oci-layout` 版本、`index.json` schemaVersion/mediaType、每个 descriptor 的 `size` 与 `digest`、manifest 的 config/layers、config 中的 `architecture` 与 manifest `platform` 是否一致。任何一个对象缺失、截断、摘要不符、无法读取都会失败，并记录到版本详情页。
2. **入库**：核验通过后，把可达对象按块写入并发计算 SHA-256，写入长度与摘要都与清单一致后才提交进内容寻址对象库（`blobs/sha256/<hex>`），并在 `portal/articles/<版号>-<架构>/` 留一份已核验产物，用于发布前复核和失败重试。发布员选中本地的**未压缩** `.tar`/`.oci` 时直接就地读取，不再落盘一份完整解包副本；只有核验通过的字节会被留存，留存内容在提交后再次核对大小与 SHA-256。`.tar.gz`/`.zip` 等压缩包仍先安全解压到临时目录。任何归档截断、核验失败或写盘失败都会在网页说明原因，并清理本次暂存，不留下半截产物。
3. **首份为准**：同一 `(版号, 架构)` 只有首份核验通过的产物生效；之后的同名同架构产物会提示“已有核验通过的产物（保留首份）”。
4. **自动发布**：某版本所配置的架构全部到齐后，组合出嵌套索引并原子替换 `index.json` 中该标签的引用。推送前会重新核验样板产物与所有被引用对象，防止对象库里的文件被删后仍指向空对象。
5. **只升不降**：标签只向数字版号更高的版本切换。更低版本即使齐了也不会回退标签；`reconcile` 只会选择“高于当前版本且最完整”的那个版本发布，不会让标签逐版抖动。
6. **失败保留**：写 `index.json` 失败时返回错误、状态里记录 `publishError`，现行标签仍指向旧版本，界面提示“发布写入失败，沿用现行标签”。重新提交该版任意已核验产物，或点「重试发布」，会重新走发布流程。
7. **隔离**：某版核验慢/失败只会卡住它自己；后台 `Reconciler` 线程（默认每 5 秒）与每次提交后的 `reconcile()` 都会尝试发布其他已齐的更高版本。

## 页面与接口

| 路径 | 作用 |
| --- | --- |
| `GET /` | 版本总览：每版每架构状态、缺失架构、现行标签、上传/选择产物 |
| `GET /versions/<版号>` | 版本详情：清单/config 摘要、缺失架构、最近核验记录与对象级明细 |
| `POST /submit` | 表单提交（`artifact` 文件 / `local_path` 本地产物），逐项隔离 |
| `POST /publish/retry/<版号>` | 重新核验已存产物并重试发布 |
| `POST /submit/json` | `{"paths": [...]}`，给 CI 调用，返回每项核验结果 |
| `GET /tags/<tag>/index.json` | 下载现行标签指向的镜像索引（`application/vnd.oci.image.index.v1+json`） |
| `GET /exports/current.oci` | 下载现行标签的完整 OCI 布局 tar（含 index、ocilayout、全部 blob） |
| `GET /healthz` | 健康检查 |

用下载到的布局可以直接离线加载：

```bash
tar -xf latest-1.4.2.oci.tar -C /tmp/oci
# 例如用 skopeo 复制成本地 docker 镜像
skopeo copy oci:/tmp/oci:latest docker-daemon:app:1.4.2
```

## 配置项

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `RELEASE_DATA_DIR` | `/data` | 对象库、状态、已核验产物 |
| `RELEASE_ARTIFACT_DIR` | `/artifacts` | 发布员可选的本地产物目录 |
| `RELEASE_TAG` | `latest` | 共用标签名 |
| `RELEASE_ARCHES` | `amd64,arm64` | 要求的架构集合 |
| `RELEASE_VERIFY_WORKERS` | `4` | 核验线程数 |
| `RELEASE_RECONCILE_INTERVAL` | `5` | 后台发布检查间隔（秒） |
| `RELEASE_MAX_UPLOAD_BYTES` | 4 GiB | 单次上传请求上限 |
| `RELEASE_MAX_BLOB_BYTES` | 4 GiB | 单个 blob 上限 |
| `RELEASE_MAX_UNCOMPRESSED_BYTES` | 16 GiB | 解压后上限（防 zip/tar 炸弹） |
| `RELEASE_MAX_EXTRACTED_BYTES` | 32 GiB | 目录上传总大小上限 |
| `RELEASE_MAX_JSON_BYTES` | 16 MiB | 清单/索引 JSON 上限 |
| `RELEASE_SECRET_KEY` | 本地固定值 | Flask session 密钥 |
| `RELEASE_DEBUG` | `false` | 调试模式 |

## 本地开发与测试

```bash
python3 -m pip install flask pytest gunicorn
python3 -m pytest tests -q
python3 -m gunicorn --bind 127.0.0.1:8080 --workers 1 --threads 8 wsgi:app
```

生成演示产物：

```bash
python3 scripts/make_sample_oci.py /tmp/demo --arch amd64 --version 1.0.0
python3 scripts/make_sample_oci.py /tmp/demo --arch arm64 --version 1.0.0
RELEASE_ARTIFACT_DIR=/tmp/demo RELEASE_DATA_DIR=/tmp/demo-data python3 -m gunicorn wsgi:app
```

测试覆盖：版本解析与名称分类、对象缺失/截断/摘要不符/重复键/架构冲突、首份保留、自动发布、只升不降、写失败保留旧标签与重试、缺失架构展示、索引与布局下载、解压路径穿越/链接/压缩炸弹、后台 reconciler 与重启后状态恢复。

## 部署注意

- 单进程运行（`--workers 1`）：状态由进程内锁 + `flock` 文件锁保护；`Reconciler` 是进程内线程。若要横向扩展，需要改为外部任务队列。
- 服务面向可信内网的发布员，未内置账号体系；如需公网暴露，请在前面加反向代理与认证。
- 上传的归档按不可信数据处理：拒绝绝对路径、`..` 越界、符号/硬链接与超限解压。
- `/data` 需要被持久化；`index.json` 与 `portal/state.json` 都用原子替换写入，断电后不会留下半写文件。
