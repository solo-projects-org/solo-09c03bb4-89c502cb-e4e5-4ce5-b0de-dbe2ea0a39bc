# 夜班公交接驳核对台（nightbus）

Flask 单实例网页 + SQLite，用于夜班公交换表时核对末班到站后的接驳是否仍然成立。
首次导入一个服务日的站点到发时刻与接驳约定；之后每次换表选中线路、上传这些线路的
完整新版 CSV，只重算相关约定，断接则整批退回。通过后新时刻与每个约定下可查询的
接驳班次在同一事务里一起生效。

## 快速启动（Docker Compose）

```bash
docker compose up --build -d
# 打开 http://localhost:8000
```

首次打开点“一键载入内置样例”，或“前往首次导入”上传 `samples/` 下的文件。
数据存放在命名卷 `nightbus-data`（容器内 `/data/nightbus.sqlite3`）。

无 Docker 时本地运行：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
NIGHTBUS_DB=./data/nightbus.sqlite3 NIGHTBUS_SAMPLES=./samples \
  gunicorn --bind 0.0.0.0:8000 app:app
```

## 数据格式与规则

**站点到发时刻**（`samples/stop_times.csv`）：

```csv
route_code,route_name,stop,trip,arrival,departure
A,A 线,中央站,A1,23:58,24:00
A,A 线,东门,A1,24:12,24:13
```

- 时刻从服务日零点计分钟，**过午夜继续累加**：`24:00 = 1440`、`25:10 = 1510`，上限 `47:59`。
- `arrival` / `departure` 至少填一个；只填一个时另一项沿用该值。
- 同一线路同一班次在同一站点只允许一条记录；出发不得早于到达。
- 表头支持中英文别名（`线路 / 站点 / 班次 / 到达时刻 / 发车时刻` 等）。

**接驳约定**（`samples/connections.csv`）：

```csv
stop,arr_route,arr_trip,conn_route,min_minutes,max_minutes
中央站,A,A1,B,3,15
```

含义：到达线路 `arr_route` 的班次 `arr_trip` 在 `stop` 到站后，接驳线路 `conn_route`
从同站发车的班次，等待分钟须落在 `[min_minutes, max_minutes]` 内，**两端都含**。

约定不重复（同一站、同一到达班次、同一接驳线路只有一条），调窗口请改这条约定。

## 核对与生效逻辑

1. **首次导入**：整表校验，任何一条约定“到达班次缺失”或“无车可接”都会整批不导入。
2. **换表上传**：勾选线路（可多选），上传这些线路的全量 CSV（可多文件）。
   - 文件必须覆盖全部所选线路，且不得包含未选线路；
   - 所选线路的旧时刻被整体替换（文件中没有的班次视为取消）；
   - 只重算 `arr_route` 或 `conn_route` 命中所选线路的约定；
   - 任一约定断接 → 批次标为“已退回”，**不写任何已生效数据**（连未断接的约定也不会先落库）。
3. **发布**：发布会重新用“当前已生效数据 + 本批新时刻”再算一遍所有相关约定，因此
   一定计入此前已生效的其他改动；仍断接则退回。通过后在同一事务内写新时刻、
   替换这些约定下的可查询接驳班次、把版本号 +1。
4. **并行换表**：不同线路且不共享任何约定的批次互不影响，可以先发布其中一个。
   若两个批次的约定集合相交，页面会提示“核对后已有涉及本批约定的批次生效”，
   发布时也会合并复核最新数据。
5. 同一线路若上传了更新的批次（批次号更大）并已生效，旧的同线路批次会被拒绝发布，
   避免用过期 CSV 覆盖新时刻。

“无车可接”的判定看接驳线路在**该站点的发车时刻**落在窗口内；同一班次不会接自己。

## 页面

- **总览**：服务日、发布版本、线路、最近批次。
- **换表上传**：选线路 + 上传完整 CSV，提交即核对。
- **批次**：每次上传的核对结果，逐条列出可接班次、断接原因、相比上一版的班次增减；
  可重新核对 / 发布 / 删除未生效批次。
- **约定查询**：按站点、线路筛选；点进每条约定看当前可接的接驳班次。
- **数据自检**：用当前已生效时刻重算，并与存储的可接驳班次比对，用于确认换表生效后数据一致。
- **变更日志**：导入、核对、发布、退回等操作留痕。

## 命令行试算（只读）

核对期间不想建批次时，可先跑只读试算（不会写数据库）：

```bash
python check_dry_run.py --db data/nightbus.sqlite3 --routes B samples/stop_times_v2_broken.csv
python check_dry_run.py --db data/nightbus.sqlite3 --routes A samples/stop_times_v2_a.csv --json
```

退出码：`0` 全部可接，`1` 存在断接，`2` 输入错误。

## 样例

| 文件 | 说明 |
| --- | --- |
| `samples/stop_times.csv` / `connections.csv` | 初始服务日，含 `23:58`、`24:40`、`25:30` 等跨午夜时刻，8 条约定全部可接 |
| `samples/stop_times_v2_a.csv` | A 线新版（整体提前约 3–5 分钟），与其相关约定仍可接 |
| `samples/stop_times_v2_b.csv` | E 线新版，与 A 线换表互不相干，可并行发布 |
| `samples/stop_times_v2_b_interact.csv` | B 线新版，只让 A2→B 多出一个可接班次，用于演示“涉及同一约定”的合并复核 |
| `samples/stop_times_v2_b_late.csv` | B 线新版，在旧时刻下可接、在 A 线新版生效后断接，用于演示发布前复核拒绝 |
| `samples/stop_times_v2_broken.csv` | B 线新版，A2→B 无车可接，用于演示整批退回 |

## 测试

```bash
pip install -r requirements.txt pytest
python -m pytest -q
```

## 实现说明

- `nightbus/parsing.py`：CSV 解析与校验（编码、表头别名、跨午夜、重复行、区间合法性）。
- `nightbus/service.py`：把已生效时刻与批次新时刻拼成“候选时刻表”，计算受影响约定、
  可接驳班次、断接原因；导入 / 核对 / 发布 / 自检都在这里。
- `nightbus/db.py`：SQLite 结构。`stop_times`/`connection_options` 是已生效数据；
  `batch_rows`/`batch_connections`/`batch_options` 是待发布批次的快照。
- `nightbus/web.py`：路由与表单，发布用 `BEGIN IMMEDIATE` 事务，SQLite 写锁保证并发时不会交错。
- 单实例单进程部署（gunicorn 1 worker + 4 threads）；SQLite WAL。

## 未完成 / 已知限制

- 只有“首个服务日 + 之后换表”的模型；换表不会切换服务日，也没有历史服务日回看/回滚。
- 批次可以删除，但没有“撤销已生效批次”的入口；如需回滚，只能按旧时刻再上传一次。
- 约定本身不能在网页上增删改，只能通过重新首次导入；换表不会新增/删除约定。
- 同一班次在同一站点重复停靠（环线两次经过同站）不支持。
- 页面未做登录与权限控制，适合内网单实例使用；生产部署请放在反向代理/鉴权之后，
  并修改 `NIGHTBUS_SECRET_KEY`。
- 未实现自动定时换表、CSV 导出、Excel 上传；未做 i18n。
- 本机没有 docker 守护进程，`docker compose up` 未能实跑；已用同样的
  “/app + /data + gunicorn 1 worker/4 threads”目录布局在本机模拟验证，镜像未构建。
