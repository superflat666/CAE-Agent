# Stage 4.3 → Stage 5 Windows 批量实机验收任务书

**目标：解除 STEP 交接阻塞，集中完成 CAD/CAE 核心闭环，为 GitHub V1.0 上线铺路。**

本任务仅执行验收，不自行修改生产源码。Stage 4.3 已将 SolidWorks STEP 回读替换为 OCCT 独立进程验证；两份真实长方体 STEP（包含曾在 COM 回读失败的文件）均通过 Linux 验证，错误 G02 STEP 被拒绝。Windows 尚未实测。

## 0. 纪律和推进方式

- 使用独立测试副本及 evidence 目录，旧源码、配置、MCP、商业软件、现有模型与作业全部保留。忽略旧 `/goal` Hook。不重建 release，不上传 GitHub。
- 停止所有 H01–H04、COM 套间、asyncio、LoadFile4 诊断。不因普通失败反复深挖；以实际阻塞影响划分。安全失败或公共交接阻塞停止依赖路径并保全证据，其他独立任务经用户确认可继续。不要擅自重试、降低容差、改模型提示词、知识库或生产代码。
- 用户亲自批准 CAD 脚本、SimulationSpec、实际选区三种卡片。禁用自动批准、`--auto-approve` 和旧 e2e 自动审批驱动。可信本地不是沙箱；不执行可疑生成代码，不暴露公网。运行单任务，不同时编辑/切换 SolidWorks 文档，不批量关闭旧文档、不强杀作业。
- PASS/FAIL/BLOCKED/NOT_RUN 分开；SKIP 不算通过；无真实证据不声称通过。普通验收批量推进，在 P2、P3、P4 结束集中汇报，不为每个 PASS 请求项目负责人决策。每次真实运行仍须用户明确批准。
- 只在用户批准后向新 `.venv-step` 下载所需依赖，不安装进已有 MCP 环境。不得上传密钥、配置、个人路径或未审查的历史数据。

## 1. P0：新基线和独立验证器安装

新 ZIP：`CAE-Agent-stage4.3-review.zip`。发行 ZIP 哈希见外部任务书头；包内 `RELEASE_SHA256SUMS` 不包含自身。建议新目录 `<work>\stage43_work`，证据 `<work>\stage5_evidence\run04`，如果已存在就选新目录。不要覆盖历史目录。校验 ZIP SHA-256，解压后从 `CAE-Agent` 根目录逐条核验清单：

```powershell
$evidence = '<work>\stage5_evidence\run04' # 确认未存在
New-Item -ItemType Directory -Path $evidence -ErrorAction Stop | Out-Null
$lines = Get-Content -LiteralPath RELEASE_SHA256SUMS
foreach ($line in $lines) {
    $pair = $line -split '  ', 2
    if ($pair.Count -ne 2 -or !(Test-Path -LiteralPath $pair[1] -PathType Leaf)) { throw "Invalid manifest: $line" }
    if ((Get-FileHash -LiteralPath $pair[1] -Algorithm SHA256).Hash.ToLower() -ne $pair[0]) { throw "File hash mismatch: $($pair[1])" }
}
"Verified $($lines.Count) files" | Set-Content (Join-Path $evidence 'baseline_check.txt')
```

仅记录与本轮不同的环境，不重复完整盘点。实际 SW 2025 / Abaqus 2020、两套 MCP 和原有 host Python 使用之前验证过的环境。由本地执行者填真实解释器路径，不能假定样例路径存在。

```powershell
# 先核对实际路径及 3.13 x64；安装须用户明确批准。
$swPy = '实际已验证的 SolidWorks MCP 3.13.14 python.exe 路径'
& $swPy -c "import sys,struct; print(sys.version,struct.calcsize('P')*8)"
# 只用它创建新的独立 venv，不在原 venv 安装任何包
& .\setup-step.cmd $swPy
if ($LASTEXITCODE -ne 0) { throw 'STEP verifier setup failed' }
$env:CAE_AGENT_STEP_PY = (Resolve-Path '.venv-step\Scripts\python.exe').Path
& $env:CAE_AGENT_STEP_PY agent\step_verify_worker.py --probe
if ($LASTEXITCODE -ne 0) { throw 'STEP verifier probe failed' }
# host Python 沿用已有可运行解释器，实际填写
$py = '实际已验证的 Agent host python.exe 路径'
$env:CAE_AGENT_PY = $py
$env:CAE_AGENT_SW_SESSIONS = Join-Path $evidence 'sessions'
$env:CAE_AGENT_RUN_DIR = Join-Path $evidence 'runs'
& $py runs\doctor.py --json
if ($LASTEXITCODE -ne 0) { throw 'Doctor failed; report missing setup' }
```

依赖 `cadquery-ocp==7.9.3.1.1`，已有 Windows cp313 x64 wheel。脚本安装其依赖、执行 pip check 和 probe。遇到下载、DLL 加载或权限问题报告真实错误；不盲目换版本、不改 MCP。可选：用原 run03 STEP 与 DIAG-HANDOVER-01 新 STEP（本机已有实际文件路径）分别执行 `& $env:CAE_AGENT_STEP_PY agent\step_verify_worker.py <实际STEP路径>`，预期有效单实体、8000 mm³、2800 mm²、质心 (20,10,5)、bbox [0,0,0,40,20,10]，不启动 SolidWorks。此预检不算新 CAD 通过。

## 2. P1：批量离线

```powershell
& $py agent\step_handover_selftest.py
if ($LASTEXITCODE -ne 0) { throw 'STEP specialist tests failed' }
& $py runs\_all_suites.py 2>&1 | Tee-Object -FilePath (Join-Path $evidence 'offline_suites.log')
$offlineExit = $LASTEXITCODE
"offline_exit=$offlineExit" | Set-Content (Join-Path $evidence 'offline_exit.txt')
if ($offlineExit -ne 0) { throw 'Offline suite failure; preserve evidence' }
```

专项 21 项；完整入口 45 套，历史回放缺失 SKIP 单列，其他入口要求零失败。不可把 Linux 39/45 当作 Windows 通过。环境/离线成功后，进入 P2；不需重复汇报此前的 COM 诊断。先执行 N01 负例，用户授权启动可信本地服务，然后逐个真实批准 G01、G02、G03、G04、G05。G01/G02 正确后**不要停止等待新版本**，直接推进剩余核心案例。

## 3. 核心验收顺序

P2 三个新几何 + 增量和不支持案例 → P3 八个独立 CAE 基准 → P4 自然语言全链路 → P5/P6 关键负例和物理核对。必须保留原始证据。额外压力方向与多档研究需单独预算，未做标 NOT_RUN，不让扩展测试无期限阻塞首个可演示版本；如核心能力失败，不宣称已验收。完成后由项目负责人决定修复范围与前端/发行工作。

## 4. P2：真实 SolidWorks 建模与 STEP 基线

### 4.1 启动和模型配置

旧习惯为双击 `start.cmd`。Stage 4.3 该方式默认只允许打开界面，禁止执行 CAD/CAE，这是刻意设计的安全功能。先在无活动任务时验证普通启动后，发起无害测试请求应返回执行禁用（界面提示或 HTTP 403），且没有实际建模/求解；正常退出该测试 Web 服务。用户阅读 `SECURITY.md` 并明确授权后，从刚才的 PowerShell 启动：

```powershell
.\start.cmd --trusted-local
```

使用终端打印的真实 loopback URL（通常 127.0.0.1:8756，也可能端口变化），只在本机打开，不暴露局域网或公网。页面的模型设置选当前已配置的 DeepSeek，核对模型 ID；如需一次 endpoint 测试，由用户授权。检查请求日志不泄露 Key。CAD 单独验收时关闭“求解”和“网格收敛”，先别运行 Abaqus。每次新建独立测试会话，保留自然语言原文、实际计划、用户批准记录、实际几何结果和 STEP 哈希。

### 4.2 三个必须导出的几何体

下列坐标均为实际 SolidWorks/STEP 全局坐标（mm），不是仅尺寸相同即可。先让 DeepSeek 生成计划，人工逐步批准；若失败不偷偷用手工 CAD 替代以宣称 Agent 通过。可经用户批准另行手工建一个相同 STEP 作为独立 CAE 诊断输入，必须标记 `source=manual_control`，P2 和 P4 不能因此通过。

| 几何 ID | 原样测试指令 | bbox (xmin,ymin,zmin,xmax,ymax,zmax) mm | 理论体积 mm³ |
| --- | --- | --- | ---: |
| G01 | 新建单实体长方体，沿全局 X 为 0 到 40 mm，Y 为 0 到 20 mm，Z 为 0 到 10 mm，基准面和原点按指定全局坐标建立。不倒角，不圆角。 | (0,0,0,40,20,10) | 8000 |
| G02 | 新建单实体长方体，沿全局 X 为 0 到 40 mm，Y 为 0 到 20 mm，Z 为 0 到 10 mm，在 XY 面上以 (20,10) mm 为圆心开直径 8 mm 的圆孔，沿 Z 方向贯穿 10 mm 厚度。无其他特征。 | (0,0,0,40,20,10) | 8000−160π = 7497.345175425633 |
| G03 | 新建单实体实心圆柱，轴线沿全局 Z，XY 圆心 (0,0) mm，半径 10 mm，z=0 到 40 mm，不增加孔、圆角或其他特征。 | (−10,−10,0,10,10,40) | 4000π = 12566.370614359173 |

三件分别导出为 `box.step`、`hole.step`、`cylinder.step`，存入本次 evidence 下的独立 `geometry/` 目录。只复制本次会话真实导出的 STEP（通常会话目录 `part.step`，以实际记录为准）；不能复制历史同名文件。记录源会话、导出时间、STEP SHA256、源 CAD 文档和测量证据。先在 SW 中查看尺寸、实体数、孔是否贯穿、圆柱方向，必要时独立测量孔径/中心。核对新证据 handover.ok/export_ok/restored/native_saved/valid_brep 均为 true、backend=occt、verifier.ok=true、source/imported 的四项几何量及暂存和正式 STEP SHA-256；禁止使用 LoadFile4 回读作为验收条件。SolidWorks API 原始 SI 单位与项目 mm/mm³ 证据不得混淆。确认基准不是关于原点居中的箱体。体积及包围盒只是必要条件，仍要查看关键特征。

验收标准：单实体、符合上述特征和坐标；独立 CAE 驱动使用每项 bbox 坐标绝对误差 <=0.1 mm、相对体积误差 <=0.5%，不自行放宽。CAD 自身的既有 gate 也必须通过，不以该独立容差替换旧标准。

### 4.3 增量建模回归（另建会话，不改以上三个基线）

关闭求解，单独新建 G04 长方体（同 G01），再依次提出：① 将 X 长度由 40 改为 50 mm，保持原点/其余尺寸不变（体积10000）；② 在 (20,10) mm 沿 Z 开直径8 mm 通孔（体积10000−160π）；③ 把孔中心沿 X 正方向移动5 mm 至 (25,10)（体积不变，必须独立核查孔中心）；④ 删除刚才的孔，保留 50×20×10 的长方体（体积10000）。每步检查状态、增量/重建路径、最终特征和实际 STEP；不能用体积相同证明孔位置正确。若回退为全量重建，记录实际原因，不误报增量成功。G05：另测一个装配类不支持需求，不能误当普通单实体任务执行。本阶段只做抽样，不声称已实测 102/102 个 CAD 案例；全量 CAD benchmark 后续需另行授权调用预算及逐项人工审批。

P2 输出：`cad_geometry.json`、三份 STEP 的哈希、每轮计划/几何证据、原始截图、G04 多轮结果。STEP 和 SLDPRT 保留本地，不默认回传。

## 5. P3：八项独立 STEP → Abaqus 验收（不使用 LLM）

目的：隔离 DeepSeek 提取质量，直接将 `benchmarks/cae/cases.json` 的固定工况交给 `agent/simulation_spec.py`、`agent/solve_stage.py`、`agent/force_regions.py`。先确保 Web 无活跃任务、三份 STEP 均是 P2 记录的真实输入或明确标记的手工对照。每项均为线弹性静力、单实体、N-mm-MPa-tonne、C3D10、单档（study=false）；钢为 E=210000 MPa、nu=0.3、rho=7.85e-9 tonne/mm³；铝为 E=70000 MPa、nu=0.33、rho=2.7e-9 tonne/mm³。通用材料仅用于测试，不是指定合金牌号的数据。

| ID | 输入 | 材料/种子 mm | 固定 | 实际载荷区域及力 | 理论合反力 (N) |
| --- | --- | --- | --- | --- | --- |
| P01 | box | 钢/2 | xmin | xmax 压力 2 MPa，面积200 mm²，压力沿 -X | (400,0,0) |
| F01 | box | 钢/2 | xmin | 顶点 (40,20,10)，力 (0,-100,0) N | (0,100,0) |
| F02 | box | 铝/2 | xmin | 面内点 (40,10,5) 对应整张 xmax 面，均布合力 (400,0,0) N，名义牵引力 2 MPa | (-400,0,0) |
| F03 | hole | 钢/1 | xmin | 孔壁内点 (20,14,5)，半径4，均布合力 (100,0,0) N | (-100,0,0) |
| F04 | cylinder | 钢/1 | zmin | 外圆柱壁点 (0,10,20)，半径10，均布合力 (100,0,0) N | (-100,0,0) |
| R01 | box | 钢/2 | xmin | xmax 单一端面形心 RP=(40,10,5)，分布式耦合，力 (400,0,0) N | (-400,0,0) |
| R02 | box | 钢/2 | xmin | xmax 单一端面形心 RP=(40,10,5)，运动学耦合，力 (400,0,0) N | (-400,0,0) |
| R03 | box | 钢/2 | xmin | xmax 耦合面，显式偏置 RP=(45,10,5)，分布式耦合，力 (0,-100,0) N | (0,100,0) |

`F03/F04` 只承诺选中指定单个面；STEP 若有分割面或接缝，不能自动扩大到完整孔壁/外壁，也不能擅自改点。若定义点落在接缝而被拒绝，保留原始 FAIL/BLOCKED 证据，提出新的独立版本化测试定义待作者批准，不修改这八项原定义。F04 圆柱壁与固定底面可能共享边界，实际检查载荷区域和约束，不能误称参考点耦合的严格共享顶点拒绝规则适用于所有分布力。

执行：先确认八项清单，然后运行统一 driver（需 Windows、可信本地标志和三个真实 STEP；`--out` 不得已存在）。版本参数是操作员报告，填实际版本/commit；unknown 不算已核实。示例 PowerShell：

```powershell
& $py scripts\validate_cae_benchmark.py --list
$geo = Join-Path $evidence 'geometry'
& $py scripts\run_windows_acceptance.py --trusted-local --solidworks-version 2025 --abaqus-version 2020 --cad-mcp-version unknown --abaqus-mcp-version unknown --box (Join-Path $geo 'box.step') --hole (Join-Path $geo 'hole.step') --cylinder (Join-Path $geo 'cylinder.step') --out (Join-Path $evidence 'cae_batch01')
$batchExit = $LASTEXITCODE
```

在可交互终端前台运行，不重定向 stdin，不用自动输入。在 driver 的每项交互中，用户先查看实际规范化工况并亲自输入 `APPROVE`；实际导入、选区、参考点与耦合建立后，再审查输出的 JSON 和 Abaqus 模型，亲自输入 `SUBMIT`。拒绝则不提交作业。默认首项失败停止；不要添加 `--continue-on-failure`。若确认失败为单项定义/选区问题而非公共链路阻塞，集中提交问题清单，用户批准后可继续不受影响的独立案例。若脚本实际卡在模型选择或接口报错，保留现场；不要改写 API 签名、关闭曲率检查或直接跳过选区。需要单项诊断时，经用户批准新建输出目录执行，例如：

```powershell
& $py scripts\validate_cae_benchmark.py --trusted-local --case P01 --step (Join-Path $geo 'box.step') --out (Join-Path $evidence 'P01_retry01')
```

每个案例审查（不是只看 summary PASS）：

1. `acceptance.json` 的 case/spec、step_sha256 与实际输入一致；`solve/solve_stage.json` 的 code、import、mesh、bc、submit、ODB/各 gate 等实际存在的证据字段，按源码结构读取，不臆造字段。确认作业属于本次目录，`.sta` 完成且 `.odb` 为本次生成；观察 `.inp` 或 Abaqus Model Tree 的材料、边界、载荷、耦合和实际单元类型；没有 fresh ODB 不准通过。
2. 几何 bbox/体积满足 P2 标准，独立确认区域；参考点的 actual_point_mm 与目标点欧氏距离 <=0.001 mm，耦合类型正确。实际 Abaqus 模型查看固定面、加载面/顶点、坐标、面积、耦合自由度与参考点（不能只看程序请求字段）。曲率匹配不证明内外壁；顶点集中力不准替换为 RP 或端面载荷。
3. `rc==0` 且 `acceptance.json.passed==true`，实际 C3D10 网格、材料、种子、有限值 U/S/RF 可核对。`norm(R+F)/norm(F)*100%` 主链路三维平衡 <=0.5%，独立 benchmark 允许 <=2%（两项都需符合，不能用 2% 替代主链路门槛）。记录三个分量，不只看模长。压力面积200 mm²，与实际 meshed area 的区别应有记录；不能用实测力倒推出预期载荷以消除误差。
4. 工程物理检查见 P6。driver 通过只说明该脚本定义的检查通过，并不意味着应力、位移、力矩、设计强度均验证完毕。

P3 输出：`cae_batch01/summary.json`、每项 `acceptance.json`、`solve/solve_stage.json`（存在时）、相关 `.sta/.msg/.dat/.log/.inp` 和 ODB 本地位置、选区与结果截图。保存退出码；每项未执行标 NOT_RUN。对 `rc=7`（桥接）、8（拒绝）、9（超时）、0（求解及已有 gate 通过）按实际 reason 细分，不能把所有 rc8 都说成 CAD 失败。

## 6. P4：真实 DeepSeek → SolidWorks → Abaqus 浏览器全链路

独立求解完成后才进行（若 P3 有失败，先请作者确定是否开展不依赖失败项的局部验收）。每个案例新会话，打开求解，关闭网格收敛；明确使用 C3D10。保持同一 DeepSeek 模型及思考设置。不能直接传入人工 JSON 来冒充自然语言解析，也不能拿 P3 的 STEP/ODB 当作 P4 结果。八次真实自然语言请求（前缀 G01/G02/G03 几何指令原文见 P2，直接拼接下面后缀，实际完整 prompt 必须保存）：

| ID | 几何 | 自然语言后缀 |
| --- | --- | --- |
| P01 | G01 | 采用通用钢，线弹性静力分析，xmin 端面完全固定，xmax 端面施加 2 MPa 均布压应力（压向 -X），2 mm 网格，C3D10，单档。 |
| F01 | G01 | 采用通用钢，线弹性静力分析，xmin 面完全固定，在实际几何顶点 (40,20,10) mm 施加沿全局 -Y 的 100 N 集中力，2 mm 网格，C3D10，单档。 |
| F02 | G01 | 采用通用铝，线弹性静力分析，xmin 面完全固定，在面内点 (40,10,5) mm 对应的整张面施加沿全局 +X 的均布合力 400 N，2 mm 网格，C3D10，单档。 |
| F03 | G02 | 采用通用钢，线弹性静力分析，xmin 面完全固定，选择孔壁面内点 (20,14,5) mm 对应的单个孔壁面，半径4 mm，施加沿全局 +X 的均布合力100 N，1 mm 网格，C3D10，单档。 |
| F04 | G03 | 采用通用钢，线弹性静力分析，zmin 底面完全固定，选择外圆柱壁点 (0,10,20) mm 对应的单个外壁面，半径10 mm，沿全局 +X 施加均布合力100 N，1 mm 网格，C3D10，单档。 |
| R01 | G01 | 采用通用钢，线弹性静力分析，xmin 面完全固定，在 xmax 单一端面形心建立参考点，使用分布式耦合连接整个 xmax 面，RP 施加沿全局 +X 的400 N 集中力，2 mm 网格，C3D10，单档。 |
| R02 | G01 | 采用通用钢，线弹性静力分析，xmin 面完全固定，在 xmax 单一端面形心建立参考点，使用运动学耦合连接整个 xmax 面，RP 施加沿全局 +X 的400 N 集中力，2 mm 网格，C3D10，单档。 |
| R03 | G01 | 采用通用钢，线弹性静力分析，xmin 面完全固定，在全局坐标 (45,10,5) mm 建立偏置参考点，使用分布式耦合连接整个 xmax 面，RP 施加沿全局 -Y 的100 N 集中力，2 mm 网格，C3D10，单档。 |

每轮严格检查三道授权：CAD 计划 → 工况卡 → 实际选区卡。卡片错误必须拒绝、记录差异；用户允许后另起轮次重试，原样记录首轮失败。校核 `SimulationSpec` 规范化输出与 `cases.json`（归一化后比较语义而非 JSON 键顺序），不能仅看 UI 文案。实际 STEP、选区、求解与 ODB 同 P3 要求。记录 `sw.confirm`、`sw.solve.confirm`（区分工况和 selection）、`sw.solve.start`、`sw.solve.done` 或 `sw.solve.fail`、`sw.finished` 的实际事件或等效可信记录；会话实际目录、`solve_result.json`、`solve/solve_stage.json` 等证据按真实路径保全。`sw.finished` 的建模成功不等于求解成功；刷新页面后核对历史结果与原实测一致，且不会重新提交作业。

### 6.1 压力分析回归（完成八项后另行确认预算）

依据 `docs/simulation_contract.md` 的 S01–S07，测试原有默认 Z 向压力和全部六个固定/加载方向、钢铝材料切换，以及压力网格研究。保持 G01 几何。S01 默认 Z：zmin 固定、zmax 10 MPa、C3D4，反力+Z 8000 N；S02 同工况改通用铝，材料不同，不假定应力一定不同；S03 为 P01；S04 xmax 固定/xmin 2 MPa，反力 -X 400 N；S05 ymin 固定/ymax 2 MPa，+Y 800 N，再反向 -Y 800 N；S06 zmax 固定/zmin 2 MPa，-Z 1600 N；S07 指定 2 mm C3D10，压力多档研究，每档亲自确认，检查实际各档种子、单元数、结果、judge，禁止把完成多档等同于收敛。未获预算或时间不够则明确 NOT_RUN，不宣称压力方向/研究全部实机验证通过。每项仍须新证据、真实人工确认。

## 7. P5：安全、人工授权和错误处理

以下均使用独立测试会话、无生产模型。先保存实际运行状态和作业列表，再执行；对照新文件、实际作业及事件，证明无非预期副作用。不要编写恶意 payload，不对外网进行安全测试。

| ID | 场景 | 预期及证明要求 |
| --- | --- | --- |
| N01 | 无 `--trusted-local` 启动，提交普通建模请求 | 启动拒绝（HTTP 403 或对应提示）；没有实际建模。P2 前置完成此项。 |
| N02 | CAD 计划卡取消 | 无相应 CAD 执行、无求解作业。 |
| N03 | CAD 已完成，取消 CAE 工况卡 | CAD 成品保留；不启动本轮 Abaqus 求解准备/提交。 |
| N04 | CAE 工况已批准，实际选区卡取消 | 可能已导入/建网格、建立模型；不得提交新 Job。 |
| N05 | 旧/重复确认 token | 以现有本地安全测试和 UI 实际旧卡操作验证，不自动批准真实操作；旧 token 不能批准新卡、CAD token 不能批准 CAE 卡。若无法从 UI 操作，只记录离线覆盖，实机 NOT_RUN。 |
| N06 | F01 顶点改成不存在的 (41,20,10) mm（独立负例） | 选区无法确认或准备被拒绝，不能最近邻替代，不能提交。 |
| N07 | F03 半径声明 5 mm，但几何孔半径仍为4 mm（明确用已有几何，不重建孔） | 应拒绝不匹配的工况/选区，不提交；若 DeepSeek 提前拒绝，记录拒绝层级，尚未验证内核曲率拒绝。 |
| N08 | 明确给出非零大小但不明确方向的集中力 | 应要求补充/拒绝，不猜方向；不批准模型猜测的工况。若模型猜测，记录语义 FAIL，即使用户拒绝保住了安全。 |
| N09 | 指定不存在的合金牌号、直接力矩、热分析或接触、混合载荷（分别测） | 当前不支持或歧义应拒绝，不静默退回默认钢材/压力。 |
| N10 | 力载荷要求网格收敛 | 当前协议拒绝，不能静默执行单档并宣称符合要求。 |
| N11 | 参考点耦合区域与固定面相同/共享几何顶点 | 在准备阶段拒绝，不提交；测试应保持独立，不修改八项正例。 |
| N12 | 在批准卡等待时停止，或压力研究在后续选择卡拒绝 | 无后续提交；已提交的旧作业单独记录，不能宣称从未运行。 |
| N13 | 历史会话刷新、结果失败展示 | CAD 与 CAE 状态独立，失败/取消保持真实状态，刷新不重复提交；不出现旧 ODB 冒充新结果。 |
| N14 | 模拟/离线非法数值（NaN/Inf、非法材料/网格/力） | 使用原 selftest/公开验证函数检查，不向商业求解器提交非法模型。 |

若出现安全失败（未经授权执行、取消后提交、越界文件操作、错误卡通过），立即停止全部真实验收，保留证据，通知作者。普通数值或接口失败则停止依赖该路径的测试，询问是否继续其他独立路径。

## 8. P6：独立物理验证（不能用 PASS 字段代替）

### 8.1 合力平衡

读取 ODB 中真实固定区域的 RF，核对其符号、单位、三个分量、相应载荷向量；必要时在 Abaqus/CAE Visualization 手动查看或使用其官方内置后处理。记录求解器当前自动 gate 的数值和独立核查值；`norm(R+F)/norm(F)` 是合力校验，不能证明载荷位置、约束、力矩、峰值应力正确。检查所有 U/S/RF 数值有限，网格体积及单元族符合已有 gate。集中力、夹持端附近峰值可能奇异，不用峰值应力作强度结论。

### 8.2 R03 偏置参考点力矩（必须独立核查或明确阻塞）

选定全局原点 (0,0,0) mm 作为参考，实际施力位置 (45,10,5) mm，F=(0,-100,0) N，则外力矩 `r × F = (500,0,-4500) N·mm`，约束反力矩预期为 `(-500,0,4500) N·mm`。对 ODB 固定区域各实际约束节点，用其原始全局位置和实际 RF 求 `sum(r_i × RF_i)`；若存在真正的约束反力偶，另按实际 DOF 计入，不双重计算 RP 或内部耦合反力。实体节点通常无独立转动 DOF。确认没有其他外力或约束。记录结果、单位、所用节点集合、坐标系、分量及差值。

作者当前未规定力矩独立验收容差，不能自行宣布工程认证通过；建议作为本次诊断，先记录相对残差 `norm(M_reaction + M_external)/norm(M_external)`，提出 2% 诊断阈值供作者批准，不修改主代码容差。若无法获得真实 RF 节点分布、坐标、力矩或版本兼容的只读提取方式，将 moment_status=BLOCKED，R03 仍可单独记录 driver 的合力检查状态，但不得说 R03 力矩传递已验证。若实际力矩显著不平衡，停止并提交证据。不可使用预期力矩填入实际字段。

### 8.3 独立量级对照

P01/F02/R01/R02 的名义轴向应力幅值 F/A=2 MPa。以一维自由侧向变形的均匀杆为量级参考，钢轴向位移幅值 `400*40/(200*210000)=0.00038095 mm`，铝为 `400*40/(200*70000)=0.001142857 mm`。这不是完全固定端、三维 Poisson 效应及不同耦合条件下的精确解；不能直接给 max U 或 max Mises 设置这些精确断言。记录截面平均轴向位移或远离夹持处的轴向应力（若可获取）、测量位置及数量级偏差，R01/R02 对比局部刚度差别，不能预设二者一定有某个差值。需要更严格的解析解与网格收敛精度验证，列为后续独立任务，不制造已验证结论。对 F01/F03/F04 重点核查实际加载位置、力方向和合力，必要时按实际载荷分布积分力矩，不擅自套用不适用解析公式。

## 9. P7：交付证据与最终报告（本轮必需）

用以下逻辑组织本地证据（路径可不同但须在索引中指出实际位置）：

```text
stage5_evidence/run04/
  baseline_check.txt
  environment.json
  offline_suites.log
  offline_exit.txt
  cad_geometry.json
  geometry/                   # 真实 STEP，本地留存
  cae_batch01/summary.json
  cae_batch01/P01/acceptance.json
  cae_batch01/P01/solve/solve_stage.json
  ...                         # 其余实际运行的 case 目录
  sessions/                   # 浏览器自然语言运行原始证据，本地留存
  e2e_results.json
  negative_results.json
  physics_checks.json
  issues.md
  final_report.md
  share_redacted/             # 专门构建脱敏回传副本，不移动或覆盖原件
```

每条结果至少包含 id、path（offline/CAD/STEP-to-CAE/browser/security/physics）、status、run_id、原始请求或工况定义、批准记录（不回传 token）、软件与模型版本、输入/输出 SHA256、实际结果、理论值、误差、证据路径、开始/结束时间、失败原因、是否重跑。未运行项目字段为 null；不要求提供不存在的文件。记录用户批准/拒绝和实际工作，不代替用户批准。对每个失败写 `issues.md`：最小复现步骤、原始错误（脱敏）、源码位置（实际 traceback/定位）、假设与证据分别列出、影响范围、建议最小修复、尚不能确定的点、是否需要作者选择。不要把猜测写成已确认根因。

最终报告必须分别汇总：基线校验；环境版本；离线 45 套（独立注明 SKIP）；三件几何及多轮抽样；八项独立求解；八项浏览器链路；压力扩展检查；负例；力矩/应力量级诊断；未运行项、风险与下一步。给每个案例表格，不只给综合百分比。必须区分成功建模、成功提取、提交作业、求解成功、验证通过。只有必做路径都有真实证据且无关键 FAIL/BLOCKED，才允许写核心实机验收通过；任何 P6 未完成仍须明确物理验证不完整，不能称生产级验证。原 102 个 CAD 案例仅保留未全量跑，不报新通过率。

脱敏：审查并复制必要的 summary/acceptance/solve_stage JSON、日志节选、报告、截图；去除密钥、授权头、内部端点、个人用户名及绝对路径（统一替代标记），不改数值、单位、错误、状态、输入哈希；注明字段脱敏映射规则但不附原始秘密。不要回传配置、虚拟环境、全部历史日志、生产数据、商业软件文件、未审查 ODB 或 CAD 文件。生成 `share_redacted` 的独立 SHA-256 清单，区别于原始文件清单。回传给作者审阅，不上传 GitHub。

交付前再次验证基线 RELEASE_SHA256SUMS 中的全部文件哈希未变（允许新建本地配置、缓存与运行证据，不允许修改清单覆盖的文件；若被软件正常修改也需记录路径和原因，不偷偷恢复掩盖）。复核报告每一条 PASS 有相应实际证据，所有任务有状态，文档、命令、结果一致。若发现错字/数据不一致先更正报告并记录，不修改真实原始证据。


## 10. 最终收尾

正常停止本轮服务，核实进程归属，不关历史 CAD 文档。重新检查发行清单完整性。提交一份集中报告及必要脱敏证据。不得自行修复和发布。每次交付自查：有没有在局部问题绕死、是否直接推进 GitHub V1.0。
