# Stage 4.4 集中修复审查（内部版本）

## 基线与证据边界

实际解压 Stage 4.3 完整 ZIP：`fff2ee1f1d130d02b94fe563ed7291f70e33d87aac03e8e96bdc193e9b58f4a6`，原清单全部校验通过。对 4.2、4.3 的源码均核实 `_DROP_CODE` 未定义调用和 `_math.sqrt(sum(x*x for x in _f))` 存在。用户转发 run04 的实机结果：G01/G02/G03/G05 通过，G04 前四步通过、第五步失败；P01 通过、F01 BC 失败、其他六项未执行而阻塞。此次未取得 run04 完整原始 ZIP（用户给出本机路径及报告），不宣称独立复核其中的 replay/ODB；不更改其验收状态。Linux 无 SW/Abaqus 实机，4.4 待 Windows 续验。

## BUG-04

- `agent/sw_incr.py`：实际调用 `_drop_code(prt.as_posix())`，将操作绑定到实时唯一活动文档与源路径，Select2 不成功不删除。保留删除内核报告。完成但不合格的删除、测量或闸门拒绝时，重新确认身份、仅丢弃本轮未保存 delta 后全量重建；本地生成失败同理。若传输异常无法确认内核调用完成，结构化拒绝而非继续发送可能重叠的修改命令；身份或关闭确认失败时不自动重建。既有 STEP OCCT 验证及发布条件不变；未对其他增量分支重构。
- `agent/sw_incr_selftest.py`：实际执行生成的删除 chunk（成功、选中失败、错误活动文档）；调用真实 replay 的 dropped 分支，用模拟厂商 I/O 检查成功提交、生成失败回退、删除失败回退、几何闸门失败回退、身份丢失拒绝、关闭失败拒绝、传输不确定拒绝。共 56 项，含原 46 项。

## BUG-05

- `agent/force_regions.py`：在 Abaqus 确定性模板显式导入 Python 2.7 `__builtin__`（Python 3 测试回退 `builtins`），用 `_bi` 限定可能被通配导入覆盖的内置函数；三维模长/距离使用标量算术，拒绝无效模长；面面积等其他规约使用真正内置函数。保持载荷方向/大小、坐标、曲率、选区、耦合自由度、人工批准、求解及平衡阈值不变。审计其他直接 Abaqus 模板中的生成器规约，没有发现同型裸 `sum(generator)`，已通过压力/旧模板不重构。
- `agent/force_regions_selftest.py`：执行真实通配导入模板而非删掉导入，构造 vendor 模块覆盖 sum 等内置名；旧 4.3 模板在同样的模拟 sum 行为下报 `TypeError: must be real number, not generator`，新模板通过。覆盖顶点、普通面、局部孔壁/外壁、分布/运动学耦合、偏置 RP 和拒绝固定点。模拟复现不是已确认的厂商内部唯一原因，也不等于 Abaqus 2020 已通过。

## 验收工具

`scripts/run_windows_acceptance.py` 新增 `--from-case`，只在新目录运行选定后缀，报告 `selected_cases_passed`、`prior_cases_not_run`、`full_suite_passed`；保留 `passed` 的全套语义，默认 fail-fast，所有批准仍为真实终端交互。异常写 traceback。`scripts/run_windows_acceptance_selftest.py` 模拟子进程成功与失败，验证不重跑 P01、不冒称全套通过。使用已打开的前台 PowerShell，结束后控制台保留，不靠强制等待或自动代答。

## 实际回归（Linux）

- 增量 56/56；force 11/11；reference 7/7；batch driver 3/3（最后一项为全套运行后增加并单独复验）；STEP 21 项、CAD 99 项、重建 81 项、求解 smoke 189 项通过。
- 完整入口 45 套，39 套成功退出、6 套因缺 `mcp` 未完成：harness_redteam、workflow_selftest、selftest_env_needles、selftest_exc_text、selftest_slow_notice、webui/selftest_web。历史 14-call replay 缺失 SKIP；不算成功证据。完整入口运行后对最终小幅测试改动分别复验 force 与 batch，未更改生产逻辑。
- 发行范围 133 个 Python 文件 AST、289 个 JSON 文件解析通过。无实际模型调用，无实际 CAD/CAE 操作；无新依赖。

## 决策与上线自检

只集中修复两个确定缺陷及续验工具；不研究 COM 导入、不更换模型、不扩展新功能、不降低闸门。复用 4.3 已通过的 STEP、环境与原始证据，只复验 G04 第五步和 F01–R03，随后完成端到端与关键负例/物理核查。当前主要风险是实际 SolidWorks 删除接口行为与 Abaqus 2020 真实命名空间/API，尚未实机验证。正式发布待核心闭环、集中修复必要缺陷、Claude 风格前端、安装与公开资料审查完成。不要把此内部包发布成 V1.0。若出现局部问题，停止受影响路径、继续独立任务，不重复无区分力实验。
