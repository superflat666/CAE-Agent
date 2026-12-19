# Stage 4.2 Windows 实机复验任务书（DeepSeek 执行版）

## 0. 背景与任务边界

开发目标是模型无关的 CAD/CAE Agent 架构，不针对 DeepSeek 写特例。Stage 4 的 G02 原生几何正确（7497.345175425633 mm³），却导出为 G01 的无孔 8000 mm³ STEP。Stage 4.1 增加唯一命名、独立回读、几何和哈希验证；Windows 45 套离线成功退出（历史回放 SKIP）、N01 通过。但 G01 建模正确后，`ActivateDoc3("零件3", False, 0, errs)` 记录 `errors=0`，随后 `source document is not active`，`SaveAs3` 未调用，没有 STEP 发布。本轮证据支持错误读取/代理比较或真实激活失败，但未确定唯一实机根因。项目负责人已用可调用、不同代理包装同一逻辑文档的模拟场景复现旧错误，4.2 修复版模拟通过。

Stage 4.2 仅修复文档身份接口：直接读取 `ActiveDoc`，不调用返回的 COM 代理；通过当前文档清单、唯一标题及规范化完整路径（未保存时为空）核实逻辑身份；区分错误码与实际激活状态；回读仅关闭能确认唯一新增的文档；记录活动文档和激活返回对象，保留 traceback。原有 STEP 回读、几何阈值、哈希绑定、授权及禁止依据实测修改验收标准不变。当前任务是实机验证这一修复及原 G02 缺陷，不是自主开发或修改源码。

## 1. 新基线与已有环境

唯一代码基线 `CAE-Agent-stage4.2-review.zip`。使用负责人随包提供的 ZIP SHA-256，先校验 ZIP 再逐条校验 RELEASE_SHA256SUMS，清单自身另计；记录解压后全体基线文件哈希。新目录 `<work>\stage42_work\CAE-Agent`（ZIP 顶层 CAE-Agent），证据 `<work>\stage5_evidence\run03`。若目标已存在，停止询问，禁止覆盖。保留 run01/run02 及旧源码。证据和任何额外诊断脚本放 run03，禁止污染被测项目。不得修改源码、提示词、知识库、依赖、容差、测试断言、模型 ID，不重新生成旧 release。

沿用 SolidWorks 2025、Abaqus 2020、DeepSeek-V4.1-Flash 和已验证的三个解释器/两个 MCP 环境；不重新安装、升级、降级。新副本配置由用户本人运行 `configure.py`，不发送未经批准的最小请求；模型密钥不得打印、复制到证据或共享。只检查 doctor 退出码、真实 MCP 路径、8756 实际状态及无其他作业，不反复进行 P0。用户确认无未保存的重要生产文档、无活跃任务；run02 的未保存测试零件若仍打开，原样保留，先确认它确实只是测试件。禁止自动关闭旧文档、删除锁、改变软件全局设置、重启商业软件。用户不得在实际导出/回读期间并发关闭、重命名、替换或编辑文档。所有执行卡仍由用户逐张授权，使用当前一次性 token。

## 2. 离线回归

以实际已确认的宿主解释器，从新项目根目录执行（`$py` 为现有 Abaqus MCP venv 的绝对解释器路径）：

```powershell
& $py runs/doctor.py --json
& $py agent/step_handover_selftest.py
& $py runs/_all_suites.py
```

预期专项 16/16、45 套成功退出，历史回放 SKIP 单列不计为回放成功。保存命令、真实退出码、stdout/stderr、耗时。不能通过删除测试或调参数提高结果。缺依赖记 BLOCKED，真实失败记 FAIL 并停止；不自行安装。复核基线。

## 3. 实机顺序

设置当前进程树 `CAE_AGENT_PY`、`CAE_AGENT_SW_SESSIONS`、`CAE_AGENT_RUN_DIR` 为本轮独立路径。新服务绑定 loopback。沿用前两轮 N01：普通模式 `POST /api/chat` (cad=true)、`POST /api/sw/turn`（空/有效请求）三入口 403，无实际建模和 turn；正常停止服务。经用户明确批准后 `start.cmd --trusted-local`（参数透传），记录进程树、实际监听端口、项目根及启动参数。不得强杀或碰其他服务。若需要发 ping，单独获得批准；已有有效配置无需反复 ping。若有权限且现有 MCP 工具可用，可在真实 CAD 操作前经用户批准仅调用 `execute_python`，传入从宿主 `agent/step_handover.py` 的 `identity_source()` 生成的只读代码，检查 `source` 与 `active` 的实际标题/路径、代理类型和 callable 标记；不得把这条探针改成激活/保存/关闭操作。探针不可用可直接进入 G01，不另装软件、不把它计为实机成功。

### G01

新独立会话；保留 run01 两份旧同名文档（若仍打开）和 run02 失败测试文档。原始明确需求：单实体长方体，全局 X=0..40、Y=0..20、Z=0..10 mm，无倒角圆角，不居中。计划卡原样展示给用户，逐卡批准。DeepSeek 生成错误计划时记录首次失败并使用现有 revise 流程，不修改模型本身。目标体积 8000 mm³、bbox [0,0,0,40,20,10]、表面积 2800 mm²、质心 (20,10,5) mm。确认实际 CAD 特征树、单实体及导出。

特别检查 replay 的 `export_activate.source/active_before/active_after/returned/errors/ok`（若本来已激活，`already_active` 正常、无 errors/returned 不算缺失）；`handover.source_document/active_before_export/imported_document/active_after_import/restore_activation/active_after_cleanup/inventory_before_export/inventory_after_import`；`export_active_before_inventory/export_active_after_export`。这些字段来自真正的 ActiveDoc 读取，不是只对 `_built` 取快照。实际调用失败要保留 `traceback`、`cleanup_traceback` 或激活 traceback（不存在则如实说明）。`handover.ok/restored` 必须 true，source/imported/source_after 的几何比较通过，暂存 STEP SHA-256 与正式 `part.step` 一致，新 native 文件名包含会话标识。验证临时回读文档已经关闭，旧文档不被关闭且导出后实际活动文档为新 G01。不得将仅 native 几何成功当成 PASS。

如 G01 再次拒绝导出，立即停止，保留新证据和失败现场，不关闭旧文档规避，不自行修 COM，不改代码。检查是否是真实激活失败、属性读取失败、路径/标题变化、LoadFile4/3D Interconnect 兼容问题或几何/哈希检查失败；只报告证据支持的结论。

### G02（仅 G01 通过后）

保持新 G01 打开，在新独立会话运行：单实体长方体全局 X=0..40、Y=0..20、Z=0..10 mm，孔心全局 (20,10) mm，半径 4 mm，沿 Z 贯穿整个 10 mm 厚度，完整圆形通孔，无倒角圆角。不引用“与 G01 相同”。逐卡人工批准，原始计划与修订记录均保存。

预期体积 7497.345175425633 mm³；bbox [0,0,0,40,20,10]；完整孔壁，两条圆边；表面积 2800−2π×4²+2π×4×10 = 2950.79644737231 mm²；质心 (20,10,5) mm。使用冻结的 CAD gate 和交接容差，不提高容差。检查实际孔心、半径、贯穿、STEP 回读的体积和几何、两份新 native 文件名不相同、暂存 STEP 和发布 STEP 哈希相同、原有文档保留以及独立回读文档关闭。尽可能以现有独立查看手段核查孔，不能因面数相同就声称拓扑等价。无独立内核时明确说明。G02 STEP 不可为 G01 的无孔 8000 mm³ 零件。

两个案例均成功后停止，不进入 G03/G04/G05 或 Abaqus。模型规划错误如已被拦截、可按正常人工修订恢复，归为模型问题；真实 Agent 缺陷立即停止。任何错误 STEP 被放行、未经批准执行、原有文档被误关、崩溃、实际激活不符、重新调整 gate 均为停止条件。

## 4. 交付与停止

提交 run03/RETEST_REPORT.md、基线哈希、离线日志、N01 结果、G01/G02 原始计划/授权、replay/session/record、完整活动文档证据、导出与回读几何、实际 STEP（脱敏前后哈希分别记录）、截图、错误 traceback、耗时（不可取得写 NOT_AVAILABLE）。记录 run01/run02 旧文档是否仍在，区分真实激活失败和代理误判，不声称唯一根因已证实除非有充分实机证据。若有阻塞，明确 PASS/FAIL/BLOCKED/NOT_RUN，未执行不计通过。证据脱敏须独立类别扫描，保留同名文档的相对路径关系和时间；新增 traceback 也可能含本机路径，不得公开凭据。保存原始本地证据，正常停止本轮服务需核实归属和用户授权，不关闭 SolidWorks/Abaqus。冻结基线复验；不自主修改、不重做 release、不提前美化前端。
