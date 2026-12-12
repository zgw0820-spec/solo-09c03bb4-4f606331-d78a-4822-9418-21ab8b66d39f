# pprof 多实例性能差分工作台

排查多实例性能退化时，畸形 `.pb.gz` 容易拖垮解析；各包局部编号互不相同、
递归栈又会让 cum 热点被重复放大。本项目提供一个**零第三方依赖**的剖析差分
网页：严格流式核验标准 pprof，跨包按「函数名 + 文件名 + 有序行帧」归一折叠
同栈，计算各函数的 **flat / cum 差值**，并流式导出 `目标 − 基线` 的最小合法
`.pb.gz`（剔除全零样本与无引用项，重导入结果一致）。

后端仅使用 Python 3.11 标准库（`http.server` + `gzip` + 自研 protobuf wire
解析），前端为原生 HTML/CSS/JS，无需构建。

---

## 1. 快速开始

### 方式 A：Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8080
# 可用 PPROF_PORT=9000 docker compose up --build 改端口
```

镜像构建时会运行 `scripts/make_fixtures.py`，在 `/app/fixtures` 生成全套
合法/畸形样例；容器内置健康检查。

### 方式 B：直接运行（本机已验证 Python 3.11）

```bash
python3 scripts/make_fixtures.py            # 生成 fixtures/（约 10 MiB，含 32 MiB 压测包）
python3 -m app.server --host 127.0.0.1 --port 8080
# 打开 http://127.0.0.1:8080
```

### 自检

```bash
python3 scripts/selftest.py                 # 151 项端到端检查（含 32MiB 内存探针与深递归导出，约 90s）
python3 scripts/selftest.py --skip-memory   # 跳过内存探针
python3 -I scripts/mem_probe.py fixtures/legal-32m.pb.gz
python3 -I scripts/deep_probe.py            # 深递归包全流程（导入→分组→导出）RSS/上限探针
```

最近一次完整运行：**151/151 通过**。其中 4,792,417 样本 / 解压约 32 MiB 的包：

- 独立探针 RSS 增量 **≈ 0.32 MiB**（预算 24 MiB），峰值 RSS ≈ 13 MiB；
- 经真实 HTTP 服务上传导入，服务进程 RSS `21,852 kB → 22,260 kB`
  （增量 **≈ 0.4 MiB**，VmHWM 相同）。

深递归回归包 `fixtures/deep-stack.pb.gz`（解压 ≈ 0.3 MiB、gzip ≈ 52 KiB；
10 000 条 samples/count 样本，每条计数 1，链长 502）：

- 旧实现把 502 帧整条复制进每个栈自己的 Location，导出解压后 **33.64 MiB**，
  超过 32 MiB 上限，新会话重导入报 `DECOMPRESS_TOO_LARGE`；
- 旧快照为每个栈展开 502 个帧元组并按展开元组排序，加入目标组时进程 RSS
  从约 15 MiB 冲到 **≈ 400 MiB**（峰值 ≈ 410 MiB）；
- 修复后导出为「每帧一个共享 Location + Sample 以重复 location_id 保留
  500 层 descend:180」的标准剖面，解压 **≈ 9.63 MiB**（< 32 MiB），
  10 000 条完整帧序列/行号/净值与 match/dispatch/descend 的 flat/cum
  全部逐链一致；全新服务「上传→下载完成」的 VmHWM 相对上传前 RSS 增量
  **≈ 13 MiB**（预算 24 MiB）。

---

## 2. 工作台使用流程

1. **导入**：拖拽/选择一个或多个 `.pb.gz`（也可点击「⚡ 一键载入演示差分场景」
   自动上传 `demo-baseline` / `demo-target` 并分组）。
   - 内置合法样例：`legal-recursive-inline.pb.gz`（4 层递归 + 3 级内联）、
     `deep-stack.pb.gz`（深递归回归：10 000 个 match:200–299 × dispatch:300–399
     组合栈，每栈再接 500 层 descend:180，链长 502，全部位于 parse.go）、
     `demo-baseline.pb.gz`、`demo-target.pb.gz`（两侧局部 ID 不同、栈归一后相同）、
     `legal-32m.pb.gz`（约 32 MiB 解压、479 万样本）。
   - 「🧪 畸形样例校验自检」会逐个上传 19 个坏包，核对错误码/偏移/压缩错因。
2. **锁定指标**：首次把包加入基线或目标时，选择该包的 `sample_type`（类型/单位）。
   会话非空后该 `(type, unit)` 全局锁定；不一致的包分组会被 409 拒绝，且不改变现态。
3. **增撤单包**：每个已导入包可「加入基线 / 加入目标 / 移出分组 / 删除」；
   基线组、目标组面板可一键撤包。一个包同一时刻只属于一个组（或在收件箱）。
4. **查看差值**：表格展示每个函数的 flat 与 cum 的基线值、目标值、`Δ=目标−基线`，
   支持搜索、仅看非零、按 Δ 排序；正数（目标更贵，疑似退化）红色。
5. **导出**：点击「⬇ 流式导出最小 .pb.gz」，浏览器直接下载
   `diff-target-minus-baseline.pb.gz`。下载走独立 chunked 流式连接，
   期间在页面增撤包不会打断下载（自检含慢速客户端并发增撤验证）。

---

## 3. 校验的 pprof 子集与错误码

解析器对 gzip 做 64 KiB 缓冲流式读取，两遍扫描：第一遍只建串表/类型/函数/位置
引用表并校验；第二遍流式解析 Sample 并立即折叠，不保留逐样本对象。

接受的标准子集（其余字段 mapping/label/comment 等在 wire 层跳过）：

- `sample_type`：type/unit 均为串表索引，数量决定 Sample 值维数；
- `sample`：`location_id` 非空、引用存在；`value` 个数必须等于 sample_type 数；
- `location`：id 非零且唯一，至少含一个有序 `line` 帧；
- `line`：`function_id`/`line` wire 类型必须为 varint，function 必须存在；
- `function`：id 非零且唯一，必须带 name(字段2) 与 filename(字段4) 索引，
  解析出的函数名/文件名非空；
- `string_table`：首项必须是 `""`，每一项严格 UTF-8 解码。

| 错误码 | 触发条件 | 报错字段 |
|---|---|---|
| `BAD_GZIP` | 非 gzip 魔数、gzip/zlib/CRC/截断错误 | `compression`（压缩错因），尽量附 `offset` |
| `DECOMPRESS_TOO_LARGE` | 解压字节 > 32 MiB（含边界内允许恰好 32 MiB） | `offset=33554432` |
| `VARINT_TOO_LONG` | varint 需要第 11 字节 | `offset`（解压流偏移） |
| `VARINT_TRUNCATED` | varint/tag 尾部断流 | `offset` |
| `SUBMSG_OVERFLOW` | 长度限定子消息声明长度越过父消息边界 | `offset`（子消息起点） |
| `TRUNCATED_FIELD` | 长度字段声明数据不足 | `offset` |
| `BAD_LINE_TYPE` | `Location.line` / `Line.function_id` / `Line.line` wire 类型错误（坏线型） | `offset` |
| `BAD_WIRE_TYPE` / `UNSUPPORTED_WIRE` | 已知字段 wire 类型不符 / 未知 wire | `offset` |
| `NON_UTF8` | 串表项非合法 UTF-8 | `offset` |
| `STRING_FIRST_NOT_EMPTY` | 串表首项不是空串 | `offset` |
| `BAD_ID` | Location/Function 缺 id、id=0、id 重号 | `offset` |
| `DANGLING_REF` | 越界串表索引、Line→Function、Sample→Location 悬空 | `offset` |
| `EMPTY_STACK` | Sample 的 `location_id` 为空 | `offset` |
| `VALUE_DIM_MISMATCH` | Sample 值维数 ≠ sample_type 数 | `offset` |
| `NO_SAMPLE_TYPE` / `BAD_FUNCTION` / `BAD_LOCATION` | 缺样本类型 / 函数缺名或文件 / 位置无行帧 | `offset` |

所有解析失败返回 **HTTP 422**：

```json
{"error":{"code":"VARINT_TOO_LONG","message":"varint 超过 10 字节上限…","offset":12}}
```

坏包在附加进会话之前就被拒绝，会话包列表与差分快照保持不变；解析异常在请求
线程内捕获，服务进程不退出（自检会在全部坏包上传后比对会话状态与 diff 字节）。

---

## 4. 归一折叠与差值语义

- **帧身份**：`(函数名, 文件名, 行号)`（不含各包局部 Function/Location ID）。
- **有序栈链**：`Sample.location_id[0]` 是叶位置（leaf）；一个 Location 的
  `Line` 按内联顺序从最内到最外；链按 `叶位置首行 → … → 根` 拼接。
  跨包只要有序帧序列相同即折叠为同一栈，值按维度求和。
- **flat**：样本值计入链首（叶位置第一行）所属函数。
- **cum**：遍历该样本整条链，同一 `(函数名,文件名)` 在**同一样本内只计一次**
  —— 递归自环（如 `parse → parse → parse`）与重复内联帧不会放大 cum。
- 分组聚合为各包折叠映射之和；`Δflat = flat_目标 − flat_基线`，
  `Δcum = cum_目标 − cum_基线`。

演示场景的手算预言（`fixtures/demo-expected.json`，自检逐项断言）：

| 函数 | Δ flat | Δ cum | 说明 |
|---|---:|---:|---|
| parse（递归栈 R，值 100→160） | +60 | +60 | 三层 parse 帧 cum 只计一次 |
| main（N，200→260） | +60 | +60 | |
| lex（新栈 J，0→70） | +70 | +70 | 目标新增热点 |
| add（内联 I 叶，50→40） | −10 | −10 | flat 取内联首行 add |
| handle（内联外层 + H 栈） | −20 | −30 | cum 合并内联样本与独立 H 栈 |

---

## 5. 导出格式与一致性

`GET /api/sessions/{id}/export` 以 HTTP chunked + gzip 流式输出
`diff-target-minus-baseline.pb.gz`，内容是**全新最小 Profile**：

- 仅 1 个 `sample_type`（会话锁定的 type/unit）；
- 每个 `目标栈和 − 基线栈和 ≠ 0` 的归一栈写 1 个 Sample，全零净栈丢弃；
- **帧共享编码**：每个不同的帧身份 `(函数名, 文件名, 行号)` 只写 1 个
  Location（内含 1 个有序 Line），Sample 的 `location_id` 按叶→根顺序
  引用这些共享 Location；递归/重复帧（如 500 层 `descend:180`）表现为
  同一 Location id 在链中重复 500 次，因此完整帧序列、行号与层数逐帧
  保留，而不会把整条深链在每个栈里重复序列化（旧的「每栈一个含全部
  Line 的 Location」在 10k×502 场景会产出 33.6 MiB 解压数据，越过上限）；
- Function 按 `(name, file)` 去重，串表首项 `""` 且只含被引用字符串，
  无任何无引用项；不写 mapping/label 等多余字段；
- 序列化按小消息增量写出（`app/pprofwrite.py` 直接向 gzip 流累积
  bytearray），导出内存恒定。

一致性验证（自检第 5 节）：导出文件经 HTTP 重新上传到全新会话、加入目标组、
锁定同一指标后，得到的每个函数 flat/cum 差值与原会话完全一致。

---

## 6. HTTP API

| 方法与路径 | 说明 |
|---|---|
| `GET /api/health` | 存活检查 |
| `POST /api/sessions` | 创建会话 → `{id, state}` |
| `GET /api/sessions/{sid}` | 会话状态（指标锁、包摘要、基线/目标 pid 列表） |
| `POST /api/sessions/{sid}/packages?filename=x.pb.gz` | 原始请求体即 `.pb.gz`（`Content-Type: application/gzip`）；支持 `Expect: 100-continue` 与 chunked |
| `DELETE /api/sessions/{sid}/packages/{pid}` | 删除已导入包 |
| `POST /api/sessions/{sid}/assign` | `{pid, group:"baseline\|target\|null", metric?:{type,unit}}`；首次分组必须带 metric |
| `POST /api/sessions/{sid}/metric` | 显式锁定指标 `{type,unit}` |
| `GET /api/sessions/{sid}/diff` | `{metric, stats, rows:[{name,file,flat_baseline,flat_target,flat_diff,cum_*}]}` |
| `GET /api/sessions/{sid}/export` | 流式下载差分 `.pb.gz` |
| `GET /api/fixtures` | 内置样例清单（含期望错误码） |
| `GET /fixtures/{name}` | 下载内置样例 |
| `GET /` | 工作台页面 |

curl 示例：

```bash
SID=$(curl -s -X POST localhost:8080/api/sessions | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

curl -s -X POST "localhost:8080/api/sessions/$SID/packages?filename=baseline.pb.gz" \
  -H 'Content-Type: application/gzip' --data-binary @baseline.pb.gz
# → 201 {"package":{"pid":"...","sample_types":[{"type":"samples","unit":"count"}], ...}}

curl -s -X POST "localhost:8080/api/sessions/$SID/assign" \
  -H 'Content-Type: application/json' \
  -d '{"pid":"<pid>","group":"baseline","metric":{"type":"samples","unit":"count"}}'

curl -OJ "localhost:8080/api/sessions/$SID/export"
```

会话保存在服务进程内存中（线程安全；导出时取不可变快照后释放锁，因此慢速
下载期间的增撤包不会影响在途导出，也不会被其阻塞）。重启容器即清空。

---

## 7. 目录结构

```
app/
  pprofio.py      # 缓冲流式 gzip + protobuf wire 严格解析、两遍扫描、全部错误码（含 packed location_id）
  engine.py       # 会话/指标锁、全局帧 intern、跨包折叠、flat/cum 聚合、紧凑不可变快照
  pprofwrite.py   # 最小差分 Profile 的流式 gzip 导出（共享帧 Location，深链不膨胀）
  server.py       # stdlib ThreadingHTTPServer：JSON API、上传落盘、chunked 导出、静态页
  web/            # index.html + styles.css + app.js（原生前端）
scripts/
  make_fixtures.py  # 生成全部合法/畸形夹具与 demo 预言、manifest.json（含 deep-stack）
  mem_probe.py      # 新进程导入 32MiB 包的 RSS 增量探针
  deep_probe.py     # 深递归包「导入→分组→导出」全流程 RSS 与 32MiB 上限探针
  selftest.py       # 151 项端到端自检（含深递归导出逐链一致性）
  ui_smoke.mjs      # jsdom 驱动的页面冒烟
fixtures/           # 生成的样例（Docker 构建时重新生成）
Dockerfile / docker-compose.yml / .dockerignore
```

## 8. 设计备注

- **内存**：上传先 spool 到临时文件，解析不落全量解压字节；解析器两遍扫描且
  第二遍边解析边聚合，会话只保留每包每维度的折叠字典与全局帧表，内存随
  「唯一栈/函数数」而非样本数增长。差分快照只保存紧凑的 varint 链键与冻结的
  帧表元组，**不为每个导出栈展开 502 个帧元组、也不按展开帧构造排序键**
  （旧实现在 10k×502 场景因此峰值多占约 400 MiB）；导出器逐条流式写共享
  帧表，内存恒定。
- **深递归导出**：导出剖面用「每帧一个 Location + Sample 重复 location_id」
  表示任意长有序链，递归自环与重复内联帧在重导入后逐帧还原；导出解压体积
  与链中「帧引用数」线性相关且远低于旧的逐栈全 Line 复制布局，32 MiB 解压
  上限对原场景保留充足余量。解析器同时接受非 packed 与标准 packed 的
  `Sample.location_id`。
- **健壮性**：`ThreadingHTTPServer` + 每请求线程；所有输入异常被分类为结构化
  4xx/5xx，坏输入不会杀死进程；上传成功后才挂入会话。
- **可移植**：无第三方依赖，`python:3.11-slim` 即可构建；前端无 CDN/构建步骤，
  离线可用。
