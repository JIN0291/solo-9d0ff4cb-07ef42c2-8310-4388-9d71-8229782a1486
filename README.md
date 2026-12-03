# 扫描册页缩略样张核对工具（Flask + Pillow）

排版员拿到多册扫描稿后，用本工具把**两批 ZIP** 同时提交到网页：每批 ZIP 内按册
分成若干**子 ZIP**，子 ZIP 内是 PNG 扫描页。后端读完子包即派发缩图任务，全部
缩图齐备后按**册名 → 页名（自然排序）**排成一张 PNG 样张，供下载核对页序。

- 网页可一次提交两个批次（`批次 A` / `批次 B`，也可只交一批），也支持两个标签页
  各自并发提交；
- **展开与渲染共用两个工位**：一个固定 2 线程的任务池同时承担外层/子 ZIP 解压、
  PNG 解码缩图、样张合成；同一批的多页缩图最多两路并行，两批同时派出的任务在
  同一队列里公平调度、全部跑完（已用并发测试与线上峰值 `peak_active=2` 验证）；
- **缩图全局像素额度闸门**：扫描页尺寸差异大，两张大图同时解码会挤占内存。
  两个工位之外再加一道全局额度——每页按**原图宽 × 高**占用额度，开工前确认
  有余量才放行；缩图**结束或失败都归还**。校样页可查看两个工位合计占用的
  像素数（上限/已用/余量/解码页数/等待页数），并**在线调整总像素上限**：
  改限时已开工的页照常做完，未开工的页按新上限处理；
  **单页自身就超过上限**时，页面卡片与失败清单报出`册名 / 页名 / 原因`，
  该批标记失败且不出样张，其它批次照常运行；
- **等额度的页不占工位**：等额度的页停在独立的缩图调度器队列里，只有拿到额度
  才投入工位池，因此外层/子 ZIP 解包、样张合成等任务在额度吃紧时仍可照常派工；
- 编排采用“每批一个编排线程 + 工位池叶子任务”的结构，编排线程与额度调度线程
  都不占工位，工位任务之间不互相等待，不存在池内死锁；
- **一页解码失败**：页面卡片标出 `册名/页名/错误原因`，该批标记失败且**不生成
  样张**（下载接口返回 409）；另一批照常处理、照常出样张；
- 页面每秒轮询各批状态：阶段、册/页计数与进度条、每册展开与缩图进度、失败页清单、
  事件日志、工位占用（`active/2`）与像素额度占用（额度面板每秒刷新）；完成后可在
  页内预览样张或下载 `{批次名}_缩略样张.png`；
- 支持中文册名/页名（自然排序认识 `page_2 < page_10` 与 `第一册 < 第二册 < 第十册`），
  Docker 镜像内置 `fonts-noto-cjk`；本地可用环境变量 `PROOFSHEET_FONT` 指定中文字体；
- 提供 `Dockerfile` 与 `docker-compose.yml`，一条命令启动。

## 目录结构

```
app/
  __init__.py
  pool.py          # StationPool：两个共用工位的任务队列
  budget.py        # PixelBudget 全局像素额度（可在线调限）+ RenderScheduler 缩图闸门
  imaging.py       # 安全解包(zip-slip 防护)、自然排序、缩图、样张几何与绘制、字体
  jobs.py          # Job 状态 + JobManager 批次编排（每批一个编排线程）
  server.py        # Flask 路由 / API / 应用工厂（gunicorn 入口 app.server:app）
  templates/index.html
  static/styles.css
  static/app.js    # 原生 JS：提交、拖拽、轮询、卡片渲染、额度面板、样张灯箱
tests/
  fixtures.py      # 现场绘制扫描页并打包出 batch_a/batch_b/batch_bad/notazip 夹具
  test_pipeline.py # 排序、工位并行、两批并发、失败隔离、像素级页序核对
  test_budget.py   # 额度记账/归还、等额度不占工位、在线改限、超限失败、端到端
  test_http.py     # Flask test_client：两批同表单、并发 POST、轮询、下载、额度 API、错误码
Dockerfile
docker-compose.yml
requirements.txt
```

运行期数据（上传 ZIP、解压中间产物、缩图、样张）默认在 `./data/<job_id>/`；
Compose 把 `./data` 挂载进容器 `/app/data`。

## 输入格式

```
批次A.zip （网页“批次 A”）
├── 第一册.zip
│   ├── 001.png
│   ├── 002.png
│   └── ...
├── 第二册.zip
│   └── ...
批次B.zip （网页“批次 B”，结构相同）
```

- 外层 ZIP 中递归发现 `*.zip` 作为册级子包，册名取子 ZIP 文件名（重名自动加序号）；
- 子 ZIP 内递归收集 `.png`（大小写不敏感），页名取相对路径；按自然键排序；
- 兼容写法：外层 ZIP 内没有子 ZIP、直接含 PNG 时，整批按一册处理；
- 所有解压都做 zip-slip 路径校验，拒绝绝对路径与 `..` 越界成员。

## 本地运行

需要 Python 3.11+ 与 Pillow/Flask（见 `requirements.txt`）。

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 可选：指定中文字体（无 Noto CJK 时）
export PROOFSHEET_FONT=/path/to/NotoSansCJK-Regular.ttc
# 可选：两个工位合计的缩图像素上限（每页按原图宽×高计，默认 1600 万）
export PIXEL_BUDGET_LIMIT=16000000
python -m app.server        # 默认 0.0.0.0:8000，threaded
# 打开 http://localhost:8000
```

生产方式也可用 gunicorn（与 Docker 一致）：

```bash
gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 \
  --timeout 600 app.server:app
```

> 任务状态保存在单进程内存中（后台线程），因此 gunicorn 必须是 **1 个 worker**
> （已在 Dockerfile/Compose 中固定）；多 worker 会导致轮询看不到其它进程的任务。
> 上传大小默认上限 2GB，可用 `MAX_UPLOAD_BYTES` 调整；像素额度默认 1600 万，
> 可用 `PIXEL_BUDGET_LIMIT` 调整初始值，运行期还能在校样页或 `POST /api/budget`
> 在线修改。

## Docker Compose 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
# 数据与样张落在宿主机 ./data/
docker compose logs -f
docker compose down
```

镜像基于 `python:3.11-slim-bookworm`，安装 `fonts-noto-cjk` 与
`fonts-dejavu-core`，用 gunicorn（1 worker + 8 线程）启动，自带
`/api/health` 健康检查。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/` | 上传与进度页面（含像素额度面板） |
| `POST` | `/api/batches` | `multipart/form-data`，字段 `batch_a`、`batch_b`（均可选，至少一个）；返回各槽位 `{id,name,slot}` |
| `GET` | `/api/jobs` | 全部批次状态（前端轮询） |
| `GET` | `/api/jobs/<id>` | 单批状态：阶段、计数、册列表、失败页、事件、`sheet_url` |
| `GET` | `/api/jobs/<id>/sheet` | 预览样张 PNG；加 `?dl=1` 为附件下载（文件名含中文） |
| `GET` | `/api/budget` | 像素额度现状：`limit/used/available/held_pages/pending/in_flight` |
| `POST` | `/api/budget` | 在线调整总像素上限，JSON `{"limit": 整数}` 或表单字段 `limit`；返回新现状与 `changed_from`，非法值返回 400 |
| `GET` | `/api/health` | `{ok, stations, active, queued, peak_active, pixel_limit, pixel_used, pixel_available, pixel_held_pages, render_pending, render_in_flight}` |

批次状态：`processing`（`stage` 为 checking / expanding_batch /
expanding_volumes / rendering / composing）→ `done` 或 `failed`。

### 像素额度语义

- 每页额度 = 原图 **宽 × 高**（只读取 PNG 头部尺寸，不提前解码整页）；
- `used` 是两个工位上**正在解码的页**合计占用的像素；`pending` 是已排队但
  还没拿到额度的页数（不占工位），`in_flight` 是已拿额度、解码中的页数；
- 缩图任务成功或抛错都会 `release`，因此解码失败后额度立刻可被后续页使用；
- 在线调小上限不会回收已占用额度：`used` 可能短暂高于新上限，期间新申请
  继续等待，随任务归还自然回到上限内；已开工的页一律照常做完；
- 单页像素 > 当前上限时，该页不申请额度、不进工位，直接以失败结果返回
  （错误文案含实际像素与当前上限），所在批次不出样张。

## 自测

```bash
python -m unittest discover -t . -s tests -v
```

`tests/fixtures.py` 会用 Pillow 现场绘制带主色块的扫描页并打包（不依赖任何外部
下载数据）；其中 `batch_a.zip` 的页名故意逆序写入，用于验证排序来自页名而非
ZIP 顺序；`batch_bad.zip` 的 `坏册/broken.png` 是截断的真实 PNG，用于触发解码失败。

### 本次实际执行过的验证（开发环境 Python 3.11 / Flask 3.0.3 / Pillow 10.4.0）

1. `python -m compileall app tests` 通过；`node --check app/static/app.js` 通过。
2. 全量 unittest **32 项全部通过**（原 12 项 + 新增 20 项）：
   - 自然排序：`page_1 < page_2 < page_10 < page_100`；中文册名
     `第一册 < 第二册 < 第三册 < 第十册 < 第十一册`；带子目录页名排序；
   - 工位池屏障测试：2 个任务在 2 工位上真正并行（单工位会死锁超时），
     且 6 个短任务全部完成、并发峰值 ≤ 2；
   - 流水线集成：两批同时提交均 `done`；**按样张格子中心像素逐格比对预期主色**，
     证明样张上的册/页顺序与自然排序一致（不只看状态）；
   - 失败隔离：`batch_bad` 中 `坏册/broken.png` 报 `OSError: image file is
     truncated`，失败清单含册名与页名，`sheet_path` 不存在；同批好页仍计数；
     并发的 `batch_a` 正常出样张；
   - 非法 ZIP、空提交、错误扩展名、404、样张 409 等错误路径；
   - Flask test_client：一个 multipart 请求带两批、轮询、下载 PNG 魔数与
     `Content-Disposition`、两个线程分别 POST 坏/好批次的隔离；
   - **像素额度（`test_budget.py` 16 项 + `test_http.py` 4 项）**：
     额度申请/归还记账与等待唤醒；调小上限不回收已占用额度、调大立即唤醒；
     等额度的页 `pending=1` 时工位仍可执行其它任务（不占工位）；
     解码失败/头部损坏都归还额度；**改限时已开工页照常做完、未开工页按新限处理**；
     单页超限直接失败且不占额度/工位；紧额度下多页串行全部成功且 `used` 从不超限；
     `/api/budget` 的 GET/POST、JSON 与表单、非法值 400、低限整批失败（含册名/
     页名/原因）与调限后新批成功的完整 HTTP 链路。
3. 用 **gunicorn（与 Dockerfile 相同的入口和参数）** 实启服务，纯标准库驱动
   （`python -I /tmp/proof-e2e/drive.py`，夹具在独立目录生成）做真实 HTTP
   端到端，**22 项检查全部通过**：
   - 初始额度 1600 万；在线调低到 1000 万后提交 3 张 1200 万像素大图批次：
     每页报 `单页像素 12000000（宽×高）超过当前缩图像素上限 10000000…`，
     批次失败、取样张 409、失败后 `used=0`（额度归还）；
   - 同限下提交 48 万像素小图批次：正常完成并下载 PNG 样张（中文下载文件名
     `filename*=UTF-8''` 正确）；调高回 1600 万后大图批次重新提交成功出样张；
   - 截断 PNG 坏批次：解码失败、记录 `坏册/broken.png`、额度仍归还为 0；
   - 紧额度（60 万）下 10 页批次：轮询观测到 `render_pending>0`（等额度）与
     `render_in_flight>0`（解码中），全程 `pixel_used ≤ pixel_limit`，最终成功；
   - `/api/health` 整轮 `peak_active=2`，两工位并发未受闸门影响；
     生成的样张经 `Image.verify()` 校验为合法 PNG，失败任务目录均无样张文件。
4. 前端 DOM 冒烟（jsdom 加载真实 `index.html` 与 `app.js`、`fetch` 指向运行中的
   服务，**11 项全部通过**）：额度面板与顶部徽标渲染、轮询填充上限/已用/余量、
   在线改限提交与成功提示、非法值前端拦截、改后恢复同步、批次网格仍正常。
5. 人工查看生成的样张 PNG：颜色顺序、版面、页名正确；本机无 CJK 字体时中文为
   豆腐块（与既有版本相同的环境限制），Docker 镜像内置 Noto CJK 不受影响。

## 尚未完成 / 已知限制

- **本沙箱没有 Docker / docker compose 可执行文件**，因此 `docker compose
  up --build` 与镜像构建未在本机实际跑过；Dockerfile/Compose 按 Debian +
  python:3.11-slim 编写，应用入口已用同款 gunicorn 命令在本机验证，但镜像内
  `apt-get install fonts-noto-cjk` 与 pip 构建需在有 Docker 的环境首次执行确认。
- 环境中没有 Chromium/Playwright，未做真实浏览器点击与截图；前端经过
  `node --check`、jsdom DOM 冒烟和 API 端到端验证，但拖拽上传、灯箱等交互
  未在真实浏览器中人工点过。
- 任务状态保存在进程内存：容器重启后历史批次卡片不保留（`./data` 里的文件仍在，
  但没有持久化状态索引）；当前为单进程设计，不支持多 worker/多副本。
- 按需求只处理子 ZIP 内的 **PNG** 页；其它格式（JPEG/TIFF 等）会被忽略，
  不会出现在样张中。
- 像素额度按**原图像素数（宽×高）**记账，不换算实际解码字节数（RGB/RGBA、
  位深不同会有差异），定位是保守的内存闸门而非精确字节计量；额度状态与上限
  同样保存在进程内存，重启后回到 `PIXEL_BUDGET_LIMIT` 初始值。
- 缩图调度器对等待页采用**先进先出**：队首页等额度时，后面的页即使更小也
  不会插队（避免饥饿与实现复杂度）；实际扫描任务同批页尺寸接近，影响可忽略。
- 未做鉴权与多用户隔离，定位为内网排版工位工具；上传体积上限默认为 2GB。
