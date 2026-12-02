# 田间直发架的绑扎、装载与经停拆架

fixtures/site.json 登记场地和设备约定，fixtures/shift.ndjson 保存本地合成班次。所有设备、实物和数值用于演练。

## 设备约定

weigh 按 LF、LR、RF、RR 返回 kg，front_min 指 front_slots 所列两处中实测重量之和的最小值，side_limit 是单侧上限，slot_capacity 是单槽上限。accepted 或绑带 ack 都不是实际绑扎。signed 与后到 correction 是收货点的实际记录。

## 组件

- `feed.py`：设备消息回放器（上游网关）。GET /observations 续读，POST /outbox 记录发件；本地发件不代表设备已完成动作。
- `engine.py`：证据引擎（纯标准库、无 I/O）。把设备消息归并为保守的槽位/绑扎/交付状态，做逐段限值校核与可执行装卸计划。
- `service.py`：联网联调服务。轮询上游读口驱动引擎，快照落盘，并暴露查询、计划、交接班 HTTP API。

## 证据规则（引擎口径）

1. 只有「标号 + 动作位置 + 独立固定读回」三者同时成立才认领一次绑扎。`ack` 只是操作回执；没有车位的 `force` 不能定位，留档为孤儿拉力，绝不猜架。
2. 压带位置复用后，迟到拉力按（绑带标号, 纪元）归档，只归当时那次固定，不串到新纪元。
3. 读码可能只见外层码（frame_stack）；同质量在途架称重不能区分。证据不足时槽位置于 `held`，可能占用的格保留，不得转给另一订单。
4. 装车方案在接车和每个已安排卸货点之后都要满足合成车辆限值；位置不确定时展开全部可能工况，任一工况超限即判不可行。
5. 被压架可能要一起松开才卸得出（release_stack）；未交货的架保留可恢复位置与重新绑扎空间。
6. 卸架回执只说明哪件被拿走，其余物仍要查真实位置与限值。签收后纠正生成 claimed/corrected/correction 审计链：原签收方可核对换码，实签架按纠正结果交付（错点记 misdelivery），未受影响的架继续下一站。
7. 下一班可经 POST /rebase 换车型及经停计划：实际装卸状态随车交接，新车不存在的槽位不臆造，待证架转 unknown 并按新车限值重新校核。

## 运行与检查

Python 3.11 或更新版本即可，依赖为标准库。

```bash
# 全部测试（也可用 python3 -m unittest discover -v）
python3 -I test_feed.py
python3 -I test_engine.py
python3 -I test_integration.py

# 查看回放记录
python3 feed.py inspect

# 终端 1：设备网关
python3 -I feed.py serve --port 9065

# 终端 2：先续读一轮，再起规划服务（默认快照 state/shift_snapshot.json）
python3 -I service.py --once --upstream http://127.0.0.1:9065
python3 -I service.py --upstream http://127.0.0.1:9065 --port 9070
```

每行都有 cursor、event 和原始位置项 values。GET /observations 的 after 为最后读到的游标，limit 为本次读取上限，返回 items 与供下次继续的 after。POST /outbox 接受包含 device 和 command 的 JSON，用 HTTP 202 确认信封已经记录。

## 规划服务读口

| 路径 | 内容 |
| --- | --- |
| GET /state | 完整证据状态快照（含槽位、绑扎会话、签收链、校核） |
| GET /slots | 每槽 empty/confirmed/held 结论与可能占用架 |
| GET /racks | 每架位置（confirmed/uncertain/unknown/delivered）、绑扎认领、误交 |
| GET /pending | 待证架及原因（位置待证 / 绑扎未认领） |
| GET /evaluation | 接车及每个卸货点后的逐段限值校核（含全部可能工况） |
| GET /plan | 下一卸货点计划：核验、松开叠放、卸架、重布置或人工告警 |
| GET /handovers | 签收与纠正审计链 |
| GET /discrepancies | 全部证据异常（无位拉力、无固定 ack、误交、换码等） |
| POST /ingest | 直接注入一条事件（联调演练），体含 event 与 values |
| POST /rebase | 换车型/经停，体为完整场地资料，可带 route 字段 |
| GET /health | 存活、当前游标与读码器状态 |

计划里的 `reposition` 意味着移动后必须重新取得「标号 + 车位 + 固定读回」；任何只被 ack 或无位拉力支持的架都会先出核验步骤，不会被当作已固定直接装卸。
