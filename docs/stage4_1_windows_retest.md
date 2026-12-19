# Stage 4.1 Windows 复验任务书（DeepSeek 执行版）

## 0. 背景和唯一任务

本项目目标是开发与具体 LLM 解耦的工业 Agent；DeepSeek 仅是当前规划模型。旧 Stage 4 在 Windows 上 44 套离线测试成功退出（历史回放子项 SKIP），P2 G01 通过，G02 的 CAD 正确但 STEP 错误：CAD 7497.345175425633 mm³，STEP 8000 mm³；二者 bbox 相同。项目负责人独立读取历史 STEP 证实该结果。两个同名 native 文档可能导致错误导出，但未独立实机复现根因。Stage 4.1 增加唯一导出文件、独立回读、测量和哈希验证；不修改 DeepSeek 提示词和知识库，不降低任何验收标准。

你负责实机验收和证据留存，不负责自行修源码。若模型单纯生成错计划，记录模型失败，可按既有人工 revise 流程恢复；若 Agent 丢失已知状态、放行错误几何、执行错误文档操作或违反授权，则属于 Agent 缺陷。

## 1. 冻结基线与操作权限

唯一新基线为项目负责人提供的 `CAE-Agent-stage4.1-review.zip`。禁止覆盖 `<work>\stage5_work\CAE-Agent`、原始仓库、release/ 或 run01 历史证据。使用全新目录 `<work>\stage41_work`（ZIP 根目录 CAE-Agent）及 `<work>\stage5_evidence\run02`。先确认目录不存在；若已存在询问用户。验证 ZIP 文件 SHA-256 与负责人提供的值一致，复验 RELEASE_SHA256SUMS 每条（清单自身不含自身）；冻结全体文件哈希。证据脚本放独立证据目录，不污染项目。保留本次日志及第一次失败；禁止修改源码、测试、提示词、知识库、依赖或容差。运行自动生成的缓存和用户配置可单列，不当作基线文件。用户确认无未保存生产文档、无其他作业。仍使用此前已通过的 Abaqus MCP venv 宿主、SolidWorks 2025、Abaqus 2020、DeepSeek-V4.1-Flash；仅检查实际路径和实时状态，不重做繁琐 P0。用户本人配置新副本，禁止记录密钥、复制配置到证据或输出完整配置。不得关闭任何不属于本次的文档、删除锁、改变 SolidWorks 全局导入设置、重启软件或安装依赖。未经用户授权不得发模型请求、启用可信本地模式或提交 CAD/CAE 操作。每张确认卡均需用户本人明确批准；若经 HTTP 转发，绑定本次 token、记录原始卡及用户决定，禁止自动批准。

## 2. 离线复验

在新项目根目录，以已经验证的实际 Python 绝对路径（不要直接使用系统 python）执行：

```powershell
# $py 是用户上次验收确认的 Abaqus MCP venv python.exe
& $py runs/doctor.py --json
& $py agent/step_handover_selftest.py
& $py runs/_all_suites.py
```

分别保存 stdout/stderr、退出码、耗时。45 套入口，新增 1 套含 9 项模拟测试；预期全部成功退出（缺失历史回放仍单列 SKIP），并核查新增专项 9/9。任何真实代码失败停止；缺依赖只记 BLOCKED，不安装。无真实模型请求、CAD/CAE 操作。基线复验。

## 3. 启动与 P2 复验（需用户批准后）

设置当前进程树 CAE_AGENT_PY、CAE_AGENT_SW_SESSIONS、CAE_AGENT_RUN_DIR 指向新副本与 run02 独立目录，保持 loopback。重用第五阶段原任务书的 N01：非可信模式三个入口均拒绝（403），无建模/求解。正常退出服务，用户阅读安全说明并批准后 `start.cmd --trusted-local`，记录参数、PID、端口与实际 cwd。最小 ping 仅在需要且用户明确单独授权时执行。关闭旧服务须核实归属、无活跃任务并获用户批准，不强杀。不得使用此前旧版服务或历史 STEP。

### G01 — 重跑长方体

原冻结几何 X=0..40, Y=0..20, Z=0..10 mm，无倒圆角，单实体。通过 Agent 真正规划并经用户批准执行；保持 G01 文档打开。目标体积 8000 mm³，bbox [0,0,0,40,20,10]。检查独立新 native 文件名（新会话应为 `part_<session_hash>.SLDPRT`）、新 attempt 目录内 `handover_<uuid>.step` 和 canonical `part.step`；二者 SHA-256 必须相同。检查 `replay.json` 中 `handover.ok/restored` 为 true，source/imported 的实体数、体积、bbox、面积、质心及 source_after（实际 COM 记录），导出后 active doc 为 G01 自身且临时导入文档关闭。需要 GUI 由用户检查。保存本轮 STEP、完整回放和截图。G01 任一项失败立即停。

### G02 — 保持 G01 打开，在新会话重跑带孔板

为排除跨会话别名解析这一混杂因素，本次指令明确指定：全局 X=0..40、Y=0..20、Z=0..10 mm 长方体；孔心全局 (20,10)，半径 4 mm，沿 Z 贯穿 10 mm，完整圆形通孔，单实体，无倒圆角。不要引用模糊的“与 G01 相同”。记录这是澄清坐标的复验，不冒充旧首轮规划成绩。

目标 7497.345175425633 mm³，bbox [0,0,0,40,20,10]，完整圆柱孔壁、两条圆边。用户逐卡授权；保留第一轮规划及任何 revise，不把人工修正算成模型首次成功。G01 的旧文档必须仍打开（如用户另有要求，记录测试条件改变，不宣称同场景复现）。G02 native 文件与 G01 名称不同，检查两者文档身份及路径。验证本轮唯一暂存 STEP 与正式 STEP 哈希一致，G02 STEP 不得为 G01 的无孔几何。对比 source/imported/source_after 的实体数、体积、bbox、表面积、质心，核查实际孔位、半径与贯穿，不能只根据体积或面数判断。实际 GUI 核查由用户完成。优先使用现有只读独立几何查看手段，不额外安装依赖；若没有独立内核，仅记录原生与回读证据及 GUI，不能宣称独立内核已复核。记录 COM 导入报错、3D Interconnect 影响（如有），不得擅自改软件全局设置。

### 负例与增量

新专项模拟已覆盖错误 STEP/篡改哈希/源恢复/增量保留前次产物/Abaqus 导入不符。不要在真实服务上人为替换已验证 STEP 或写生产文档制造故障。G01/G02 都通过后，本轮停下交付复验报告；G03/G04/P3 仍 NOT_RUN，等待负责人下一批批准。后续 G04 必须检查增量路径复用同一验证器及实际孔心位置。模型写错但闸门或用户拒绝成功，属于预期拦截，不计架构缺陷。任何错误 STEP 被宣布成功、缺 proof 仍进入求解、未经批准执行、关闭外部文档、COM 崩溃，立即停止并保存证据。不要调整容差或根据实际测量自动修改 gate。

## 4. 交付

提交 run02/RETEST_REPORT.md、完整离线日志、G01/G02 replay.json/session.json/record.json、原始规划及确认记录、源与回读几何对比、导出 open_docs/kept_foreign/guard/save/activate/handover/step_geometry 记录、两个 STEP（原始本地哈希与脱敏交付哈希分开）、截图、错误堆栈、性能统计（无法取得 NOT_AVAILABLE）、最终基线哈希复验。区分 PASS/FAIL/BLOCKED/NOT_RUN。记录旧故障是否重现、错误是否被拦截、真实 COM 兼容性；不要把模拟通过当实机通过。关闭本次可信服务前确认无活跃任务，按用户批准正常停止；不关闭商业软件。共享证据使用独立类别脱敏扫描，保留区分文档和会话的关系，不输出密钥。本轮不要重生成 release，不自主修代码，不提前改前端。
