# 多架构镜像发布页

CI 的 amd64 / arm64 镜像分批推入本地 OCI Image Layout 后，运维在网页上为一个
**已有标签**选取两份清单，系统核对两份镜像配置中的架构与
`org.opencontainers.image.revision`（同一源码提交），并对清单及其引用的全部
blob（config + layers）做**分块**大小与摘要校验。全部通过后才生成多架构索引并
原子地拨动标签；任何一步失败都保留现役标签。

## 多进程共用一卷的并发修复（本次改动）

**问题**：同一台主机上的两个发布进程（容器）挂载同一个 OCI 卷，各自给不同
标签换版时两边都报成功，但先提交的标签会退回旧摘要。根因是
`OciLayout.update_tag` 只用进程内的 `threading.RLock` 串行化"读 index.json →
改 → 整文件写回"，两个进程的锁互不可见，后写回的 `os.replace` 整文件覆盖了先
提交者的更新（lost update）；同一标签被他人抢先换版时，持旧摘要的任务也因看
不到对方的提交而不会报冲突。

**修复**（`app/oci.py`）：

- 在 layout 目录内新增咨询式文件锁 `.index.lock`，提交标签时先取进程内线程锁，
  再对该文件取跨进程排他 `flock(LOCK_EX)`；锁内**重新读取** `index.json` 后再
  做乐观摘要校验与写回。不同标签的两笔提交因此都能保留；同一标签已被另一进程
  移动时，持旧 `expected_tag_digest` 的任务在锁内读到新值，按原语义抛
  `TagConflictError`（页面显示"冲突·需刷新"）。
- `flock` 由内核在持锁进程退出（含 `kill -9`）时自动释放，不会死锁；持锁期间
  顺手清扫崩溃进程遗留的 `.index.json.tmp-*` 临时文件。
- `index.json` 与 blob 的写回保持"临时文件 + `os.replace`"原子替换，并在替换
  后补一次目录 `fsync`（best-effort，overlay/网络盘失败时忽略），进程中途退出
  时卷上只会存在完整的旧版或新版索引。
- 样例初始化（`tools/make_sample_layout.py`）也加了卷上初始化锁
  `*.init.lock`，两个容器同时面对空卷时只有一个生成样例，另一个跳过。

配套改动：

- `docker-compose.yml` 改为两个服务 `release-page-a`（宿主 8000）/
  `release-page-b`（宿主 8001），挂载**同一个**命名卷 `oci-data`，各有一个发布
  页；页面标题通过 `PROCESS_NAME` 显示进程名，块大小可用 `CHUNK_SIZE` 调整。
- `app/server.py` 新增 `--process-name` / `--chunk-size`（及同名环境变量）。
- `app/releases.py` 保留一个默认关闭的测试钩子：设置 `VERIFY_GATE`（可选
  `VERIFY_GATE_TAG`）后，命中的任务会在验层阶段阻塞到门闩文件被删除，用于
  确定性地复现"验层期间他人换版"的交错场景；不设环境变量时完全无行为变化。

## 快速开始

```bash
docker compose up --build
# 发布页 A: http://localhost:8000   发布页 B: http://localhost:8001
```

首次启动时容器会在数据卷中生成样例 layout（`demo` 仓库）：

| 标签 | 说明 |
| --- | --- |
| `demo:latest` | 现役标签，指向 v1.0.0 的多架构索引（revision A） |
| `demo:1.1.0-amd64` / `demo:1.1.0-arm64` | 同一提交（revision B），可用于一次正常发布 |
| `demo:1.2.0-amd64` / `demo:1.2.0-arm64` | **故意**来自不同提交，用于演示同提交核对失败 |

本地运行（无 Docker）：

```bash
pip install -r requirements.txt
python tools/make_sample_layout.py /tmp/layout --if-empty
python -m app.server --layout /tmp/layout --port 8000
```

## 使用流程

1. 打开页面，"标签现状" 列出所有标签的当前摘要、类型、架构与 revision；
   点 "查看索引/清单" 可查看当前索引 JSON 及两架构清单的摘要。
2. 在 "发起发布" 选择目标标签与 amd64 / arm64 两份清单。表单下方显示
   **提交时期望的标签摘要**（即选清单时所见）。
3. 点 "校验并发布"。发布在后台异步进行，"发布记录" 实时显示进度
   （已校验文件数 / 当前 blob 字节进度）。验层期间现役标签照常可查，
   其他发布照常提交。
4. 结果：
   - **完成**：标签已指向新索引（两架构同提交、全部 blob 校验通过）。
   - **失败**：缺层 / 摘要或大小不符 / 架构不符 / 两架构不同提交等，
     现役标签不变。
   - **冲突·需刷新**：提交时标签摘要与选择时所见不同（期间有人抢先发布），
     现役标签保持为他人发布的结果，页面提示刷新。

## 实现要点

```
app/oci.py        OCI layout 读写原语（含跨进程 flock 提交锁）
app/releases.py   后台发布流水线（验层 → 同提交核对 → 建索引 → 拨标签）
app/server.py     Flask 路由（页面 + JSON API）
app/sampledata.py 样例 layout 生成（demo 仓库，含故意的不同提交对）
tools/make_sample_layout.py  样例生成 CLI（compose 启动时调用，带初始化锁）
tests/test_release.py        进程内端到端测试
tests/test_concurrency.py    多进程共用一卷的并发/崩溃测试
```

- **分块校验**：`OciLayout.verify_blob` 以 1 MiB 块流式读取 blob，累计
  sha256 与字节数，与描述中的 digest / size 比对；清单本体、config、每个
  layer 都校验，进度写入任务供页面轮询。
- **同提交核对**：架构取镜像 config 的 `architecture`，revision 取 config
  label `org.opencontainers.image.revision`（缺失时回退到清单同名注解）；
  两份清单 revision 必须非空且相等。
- **失败保留现役标签**：校验、建索引、写索引 blob 全部完成后才触碰
  `index.json`；blob 与 `index.json` 都走临时文件 + `os.replace` 原子替换，
  任何前置失败都不会改动现役标签。
- **乐观并发（线程 + 跨进程）**：提交时在 `.index.lock` 排他 `flock` 内重读
  `index.json`，比较标签当前摘要与 `expected_tag_digest`（选清单时所见），
  不一致则拒绝并提示刷新；验层阶段不持任何锁，因此现役标签可查、其他发布可
  并行提交，只有最后的拨标签被跨进程串行化。
- **崩溃安全**：`flock` 随进程退出由内核释放；临时索引在下次持锁提交时被清扫；
  原子 rename + 目录 fsync 保证卷上的 `index.json` 始终是完整文档。
- **索引产物**：`application/vnd.oci.image.index.v1+json`，两条
  descriptor 各带 `platform: {architecture, os}`，索引注解写入 revision。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 发布页 |
| GET | `/api/overview` | 标签现状 + 候选清单（架构 / revision / 关联标签） |
| GET | `/api/tags/<name>` | 标签当前描述符；索引标签附索引 JSON 与两架构清单摘要 |
| POST | `/api/releases` | `{tag, amd64, arm64, expected_tag_digest}` → 202 + 任务 |
| GET | `/api/releases` | 任务列表（状态 / 进度 / 结果） |
| GET | `/api/releases/<id>` | 单个任务详情 |

## 测试与实测结果

```bash
python -m pytest tests/ -v
```

本机 Python 3.11 + Flask 3.1 下 **18 个测试全部通过（约 8.4s）**：

- `tests/test_release.py`（11 个，进程内端到端，原有）：页面/概览/标签详情、
  正常发布、缺层、层损坏 `digest_mismatch`、两架构不同提交、架构选反、
  交错发布冲突、过期 `expected_tag_digest` 冲突。
- `tests/test_concurrency.py`（7 个，本次新增，用 `multiprocessing` 起真实
  子进程打同一个 layout）：
  - 两进程并发发布**不同标签** → 两笔索引更新都在，互不覆盖（并验证两个新
    索引 blob 均可按摘要校验）；
  - 两进程各 3 个不同标签共 6 笔并发提交 → 6 个标签全部保留；
  - 两进程用同一旧摘要并发抢**同一标签** → 恰好一个 done、一个 conflict，
    冲突信息含"刷新"，标签停在获胜者的新摘要；
  - 顺序版本：B 先提交后 A 持旧摘要提交 → conflict，索引不被回退；
  - A 在验层阶段被门闩钉住时，另一进程可正常查标签并完成另一标签的发布，
    门闩放开后 A 的提交在 B 的更新之上落地、不丢 B 的更新；
  - 提交进程在**持锁且临时索引已写好、rename 之前**被 `os._exit(1)` 硬杀 →
    卷上 `index.json` 仍是完整可解析文档、标签不变、留有临时文件；另一进程
    立即拿到锁完成发布并清扫临时文件，再次取锁不阻塞；
  - 冲突路径不遗留临时文件。
- 回归验证：把新测试拿到修复前的代码上跑，4 个核心用例如期失败
  （不同标签丢更新、6 笔提交丢失、同标签竞争无冲突、崩溃无清扫），证明测试
  确实覆盖该缺陷。

### 两个真实发布页的手工/脚本实测（本机模拟 compose 拓扑）

本环境没有 Docker 守护进程，无法跑 `docker compose up`；改用与容器内完全
相同的命令在宿主机起两个真实 Flask 进程，挂载同一份样例 layout，分别监听
8000 / 8001（脚本位于仓库外的临时目录，未纳入交付）。**22 项检查全部通过**：

1. **分别换版**：A 发布 `demo:latest`、B 同时发布 `demo:next`，两个任务都
   done；两个页面读到的两个标签摘要一致且都已生效，旧标签不受影响。
2. **同一标签交错换版**：A 的任务在验层阶段被钉住期间，B 查标签正常并完成了
   自己的发布；随后用第三个进程把 `demo:stable` 拨到另一个摘要，A 放开后提交
   得到 `conflict`（"…请刷新后重试"），两个页面上标签都保持抢先者的摘要。
3. **提交进程中途退出**：A 在任务进行中被 `SIGKILL`，卷上 `index.json` 完整
   可解析、所有标签描述符可按摘要校验；B 全程可读并成功发布 `demo:recovered`；
   A 重启后立刻接手同一卷并能看到 B 刚发布的标签。

## 未完成项 / 限制

- 本环境无 Docker 守护进程，`docker compose up --build` 未实际构建运行；
  compose 的拓扑（双服务、同一命名卷、8000/8001 两端口、各自 `PROCESS_NAME`）
  已用 YAML 解析核对，容器内启动命令（样例生成 + 起服务）已在宿主机用同一
  命令逐条实测通过。
- 使用 Flask 内置服务器（threaded），面向内网工具定位；生产部署建议换
  gunicorn / waitress。
- 无认证鉴权，需放在受信网络或反向代理之后。
- 跨进程互斥依赖 `flock`（Linux 本地文件系统 / 常规网络盘支持）；部署在不
  支持咨询锁的文件系统上时需要换成锁服务。
- 候选清单只枚举 `index.json` 顶层的 image manifest（未递归索引内嵌清单）；
  发布历史仅存于进程内存，重启即清空。
- 孤儿 blob（如冲突后未引用的索引）暂不回收；`.index.lock` 与 `*.init.lock`
  作为锁文件长期保留在卷上（设计如此，不影响布局兼容性）。
- `VERIFY_GATE` / `VERIFY_GATE_TAG` 是测试/演示钩子，生产环境不要设置。
