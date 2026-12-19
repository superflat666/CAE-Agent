# Stage 4.4 Windows 定向复验与续验任务书

## 0. 唯一目标与边界

解除已定位的 BUG-04/05，完成剩余核心闭环，随后进入前端与 GitHub V1.0 发行。不要重复 STEP/COM 诊断，不扩展载荷/分析类型，不改模型提示词、知识库、MCP 服务、现有验收标准。无需重跑已实机通过的 G01/G02/G03/G05、G04 前四步、P01。保留 run04 原证据和本地配置；失败/阻塞/未执行均如实记录。所有实际脚本、工况与选区仍由用户本人批准，任何旧确认 token 不复用。

新基线 `CAE-Agent-stage4.4-review.zip`，外部任务书首行附近列 ZIP SHA-256。解压到新的 `<work>\stage44_work`，新证据 `<work>\stage5_evidence\run05`。不覆盖 4.3 工作目录或原有验收证据，不重复生成旧 release。忽略旧 /goal Hook。`RELEASE_SHA256SUMS` 不含自身；按 4.3 任务书第 1 节验证清单后冻结源码。确认无未完成作业及旧 Web 服务监听；不关闭原有 SW/Abaqus 实例或其他文档。

## 1. 最小环境复核与离线回归

使用 run04 已通过的 host Python、两个 MCP 环境及已安装的 `.venv-step`，不重新安装依赖，不迁移 venv，不重复完整环境盘点。以下为 PowerShell 示例，必须填真实路径（不可猜测），在新项目根目录运行。

```powershell
$old = '<work>\stage5_evidence\run04'
$evidence = '<work>\stage5_evidence\run05'
New-Item -ItemType Directory -Path $evidence -ErrorAction Stop | Out-Null
$py = '已验证的实际 host python.exe 路径'
$env:CAE_AGENT_PY = $py
$env:CAE_AGENT_STEP_PY = 'run04 已安装成功的 .venv-step\Scripts\python.exe 实际路径'
$env:CAE_AGENT_CONFIG_FILE = 'run04 已验证的本地 config.local.json 实际路径'
$env:CAE_AGENT_RUN_DIR = Join-Path $evidence 'runs'
& $env:CAE_AGENT_STEP_PY agent\step_verify_worker.py --probe
& $py runs\doctor.py --json
& $py runs\_all_suites.py 2>&1 | Tee-Object -FilePath (Join-Path $evidence 'offline_suites.log')
$offlineExit = $LASTEXITCODE
if ($offlineExit -ne 0) { throw 'Offline regression failed' }
```

逐条核对清单，验证器 probe 与 doctor 均成功才推进。配置只本地引用，不输出 secret；`CAE_AGENT_CONFIG_FILE` 可避免重复录入配置。45 套入口预期全部成功退出（历史 14-call 缺失仍为 SKIP）；增量 56 项、force 11 项、reference 7 项、batch 3 项，STEP 21 项。此为新代码回归，并非重跑此前实机案例。遇到缺依赖先报告，不擅自改环境。

## 2. BUG-04：仅续验 G04 第五步

G04 的原 run04 会话已完成前四步，失败轮不计 turn；先保全该**完整会话目录**的本地副本及所有文件哈希（原会话的 SLDPRT、STEP、session.json 和 replay；不把敏感 token 公开）。确认旧会话仍为 turn=4、最后 STEP 为 50×20×10 带孔板且孔心 (25,10)、体积 9497.345175425633 mm³，核对原生文件及正式 STEP 哈希与原验收证据，且该会话无 pending 执行。原生文件名与绝对会话路径绑定：**不要搬迁/改名原会话、不要直接编辑 session.json，也不要把复制件当作原生路径**。

经用户阅读 SECURITY.md 并明确授权，在新 Stage 4.4 根目录设置 `$env:CAE_AGENT_SW_SESSIONS = Join-Path $old 'sessions'`（若 run04 实际另有位置，填原始真实根路径），使用 `start.cmd --trusted-local` 启动 loopback 服务。只选择 G04 原会话，其他旧会话不动。先检查所指原生文档与原 session 一致。此操作允许在保留旧证据备份后更新该原工作会话；若无法确认身份、无法备份或用户不授权原路径续验，则标 BLOCKED 并继续不依赖它的 P3。不要为复验而擅自关闭旧文档。

重新提交原任务“删除刚才的孔，保留 50×20×10 的长方体”。批准实际新计划卡（仅删最后孔特征，不改尺寸）。成功期望：turn=5、单实体、10000 mm³、3400 mm²、bbox [0,0,0,50,20,10]、质心 (25,10,5)，无圆柱孔；OCCT 六字段与 SHA-256 绑定满足 4.3 原标准。记录 `exec=incr` 和 `incr_delta.kind=dropped`，或有依据的 `exec=replay` 与 `incr_fallback`；全量重建成功不冒称增量删除成功，但可证明用户的删除请求可用。若返回不确定传输失败、身份不符或导出失败，不自动重试或关闭未知文档，保存证据。该局部问题不阻塞其余 P3；不为单个 COM 细节无限诊断。记录新的 replay 及旧/新哈希，保留历史四轮。

完成后经用户授权正常停止该服务，确认空闲、归属及端口释放。后续 P4 使用 run05 全新会话根目录。不得同时运行 CAD 与 P3。

## 3. BUG-05：P3 从 F01 续跑

P01 已有 run04 的成功结果，不重跑；从 `run04\geometry` 取 `box.step`、`hole.step`、`cylinder.step`，复核与 run04 证据的完整 SHA-256 一致（不能仅比较前缀或字节数）。新驱动支持 `--from-case F01`，在**已经打开的真实 PowerShell 窗口前台**执行（不要 CREATE_NEW_CONSOLE 后让子进程拥有窗口，不要重定向 stdin 或自动喂 APPROVE/SUBMIT）。若必须另开 PowerShell，使用 `-NoExit`，由用户在该窗口执行以下命令；不需要额外临时 Python 启动器。

```powershell
$geo = Join-Path $old 'geometry'
& $py scripts\run_windows_acceptance.py --trusted-local --from-case F01 --solidworks-version 2025 --abaqus-version 2020 --cad-mcp-version unknown --abaqus-mcp-version unknown --box (Join-Path $geo 'box.step') --hole (Join-Path $geo 'hole.step') --cylinder (Join-Path $geo 'cylinder.step') --out (Join-Path $evidence 'cae_batch02')
$batchExit = $LASTEXITCODE
Write-Host "P3 suffix exit=$batchExit"
```

版本参数按实际填写，unknown 不是已核实。`cae_batch02` 必须是新目录。运行 F01→F02→F03→F04→R01→R02→R03；每项用户检查工况亲自输入 APPROVE，检查实际选区后亲自输入 SUBMIT。默认首个失败停止，不加 `--continue-on-failure`。先看 F01 的 BC 准备能否通过原失败行，检查真实固定面/顶点与反力 `(0,100,0)` N；通过后继续，不再要求单项批准“是否继续”。各例的原始几何、载荷、耦合、反力和物理要求详见同包 `docs/stage4_3_windows_acceptance.md` 第 5、8 节（不改变案例定义）。F03/F04 若点在几何接缝而被拒绝，不自动放宽面点/半径检查，单列真实失败并报告；R03 核查偏置 RP 力矩（原点参考，预期约束反力矩 -500,0,4500 N·mm），未取得节点 RF/坐标则明确 moment_status=BLOCKED，不宣称验证通过。

新 summary 的 `selected_cases_passed=true` 只代表本次七项成功；`prior_cases_not_run=['P01']`，`full_suite_passed=false`、`passed=false` 是刻意保留原全套语义。退出码 0 表示所选七项全过；最终人工将 run04 P01 的独立证据与 run05 七项合并，注明版本，不伪造同版本八项通过。任何阻塞、失败、未执行须保留各自原始状态；已通过项不重跑。出现新公共代码缺陷保存一份足够证据即可，停止依赖路径，不为同一 traceback 重复七次；如果只是一个独立选区用例的问题，经用户确认可按原单例 driver 继续未受影响项，禁止修改基准或自动确认。安全/数据完整性失败停止所有相关真实执行。

## 4. P4/P5/P6 与交付

P3 核心通过后，在 `run05\sessions` 新会话根启动可信服务（用户再次明确授权），执行 4.3 任务书第 6 节原八项自然语言端到端（每项新会话；真实计划、工况、选区均人工确认），第 7 节关键负例（取消/错误选区/权限与提交边界），第 8 节物理检查。不把 P3 的 STEP/ODB 当 P4 新结果。不新增压力研究/新分析功能；可选压力扩展未获预算则 NOT_RUN。真实执行失败按原因记录；模型规划错误走既有拒绝与纠错流程，不为 DeepSeek 专属错误加特例。所有成功集中汇报，不逐项询问项目负责人是否继续。只在重大安全/公共架构缺陷、改变工况或用户授权时暂停。最后正常停止本轮服务并复核冻结源码。

输出 `Stage44_acceptance_report.md`、`Stage44_acceptance_evidence.zip`（脱敏、哈希清单、不含 token/真实配置/秘密）。报告包含：基线及最小环境检查；BUG-04 第五步前后 replay 与源/STEP 证据；P3 run04 P01 和 run05 各实际案例的索引/状态/真实 ODB/反力与物理结果；P4 事件和三道审批；关键负例；未验证/已知限制；上线判断。已通过实机证据按原版本保留，不能重写。若受阻只记录受影响路径，提供可落地的替代/最小修复，不无限开展新诊断。

**防绕死检查：** 每次交付确认是否直接解除上线阻塞、是否重复已验证问题、是否扩大范围、是否保持安全和物理证据、是否有更低成本的可靠路线。核心闭环通过即进入前端改造和发行，不为了追求完美延迟 GitHub V1.0。
