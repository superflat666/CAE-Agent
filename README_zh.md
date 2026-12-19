# CAE Agent — 自然语言驱动的 CAD/CAE 自动化研究原型

[English](README.md) | 简体中文

> **v1.0.0：本地研究预览。** Stage 6 Windows 集成抽验已完成：F01 在本机端到端跑通（单一实体、6917 个 C3D10 单元、交接闸门 `backend=occt`、终端事件 `sw.solve.done`，45 套离线测试 0 失败）。工作台界面采用精修后的 Claude 风格样式表。历史实机运行产物不随包分发，范围见 [CHANGELOG.md](CHANGELOG.md)。这些数字是在一台装有 SolidWorks 2025 与 Abaqus 2020 的 Windows 10 机器上测得的，不代表其它几何也已验收。

用一句中文描述零件，程序驱动 **SolidWorks** 把几何真的建出来，合成**一个实体**导成 STEP，
再交给 **Abaqus** 划网格、求解、把数字读回来。整个过程在浏览器里进行，每一步都留证据。

```
一句中文  →  模型写出 SolidWorks 操作  →  合成单一实体  →  STEP
                                                            ↓
                                     Abaqus 导入 → 网格 → 求解 → 读 ODB
```

**Research preview · 本地可信使用模式。**

这是一个**工具链项目**：它假定你已经在本机装好 SolidWorks 与 Abaqus，并把它们当作服务来驱动。
它不是云端产品，不代替这两款软件，也不能在没有它们的机器上建模或求解。

> **安全与能力边界：** 模型生成的 Python/COM 脚本以本地用户权限运行，静态检查与确认卡不能构成安全沙箱。仅在可信的个人本地环境使用，勿对外暴露服务。主页面提取线弹性静力工况：相对轴向极值面的均布正压强、实验性顶点集中力、按整张选定面均匀分配的合力，以及显式坐标参考点分布式/运动学耦合加载；自动面形心参考点明确拒绝。力工况支持明确的面内坐标与孔壁/圆柱壁局部曲率核查；并非任意载荷或自动特征识别。详见 [SECURITY.md](SECURITY.md)。

---

## 目录

- [它需要什么](#它需要什么)
- [三步跑起来](#三步跑起来)
- [页面上做什么](#页面上做什么)
- [正确性怎么保证](#正确性怎么保证)
- [验证这套代码](#验证这套代码)
- [知识库](#知识库)
- [目录结构](#目录结构)
- [已知限制](#已知限制)
- [许可](#许可)

---

## 它需要什么

### 本机软件

| 需要 | 说明 |
|---|---|
| **Windows 10/11** | SolidWorks 走 COM，启动脚本是 `.cmd`；只支持 Windows |
| **SolidWorks 2025** | 建模。程序会自己启动它，不必先手动打开 |
| **Abaqus 2020（含 CAE）** | 网格与求解 |
| **Python 3.10+** | 跑本仓库自己的代码 |

### 两个 MCP 服务器（别人的开源项目，各自独立）

| 服务器 | 地址 | 用途 |
|---|---|---|
| **SolidWorks MCP** | <https://github.com/alisamsam/solidworks-mcp> | 驱动 SolidWorks |
| **Abaqus MCP** | <https://github.com/Cai-aa/CAE-Agent-Hub> 的 `MCP/Abaqus（2020）` 子目录 | 通过本机 socket bridge 驱动 Abaqus 内核 |

**两者的安装方式不同，别互相套用**——下面照着各自的 README 来：

```bat
rem SolidWorks MCP：有 requirements.txt
cd <路径>/Solidworks-MCP-main
py -m venv .venv
.venv/Scripts/pip install -r requirements.txt

rem Abaqus MCP：用 pyproject.toml，可编辑安装（注意是 install -e .）
cd <路径>/CAE-Agent-Hub-main/MCP/Abaqus（2020）
py -m venv .venv
.venv/Scripts/python -m pip install -e .
```

**Abaqus 的桥要手动开一次**：在 Abaqus/CAE 里 `Plug-ins > Abaqus MCP > Start Socket Bridge`。
桥在 48152 端口监听。求解进行中程序不会碰这个桥——作业在跑时任何桥调用都会让 CAE 窗口冻住。

### 一个大模型端点

需要 **OpenAI 兼容、支持 function calling** 的接口（具体兼容性需验证）：托管 API、自建推理服务、本机 Ollama。
地址、模型名、Key 在下一步里填。

---

## 三步跑起来

```bat
rem 1. 装本仓库自己的依赖
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt
rem STEP 独立内核（64 位 Python 3.13）
setup-step.cmd

rem 2. 配置（交互式，逐项验证，只写一个 gitignore 的文件）
.venv/Scripts/python configure.py

rem 3. 启动
start.cmd --trusted-local
```

`setup-step.cmd` 仅向项目自己的 `.venv-step` 安装固定版本 OCCT，不改两个 MCP 环境或 Abaqus 内核。没有 `py -3.13` 时可传入实际 64 位 Python 3.13 路径；也可设置 `CAE_AGENT_STEP_PY` 指向已安装 `requirements-step.txt` 的独立解释器（优先于 `.venv-step`，最后尝试宿主解释器）。依赖缺失时拒绝 STEP 交付，不跳过检查。

`configure.py` 是推荐的首次配置入口。 它会逐项提问并当场验证：

1. **大模型端点**（到 `/v1` 为止）、模型名、API Key；
2. **Abaqus MCP 的目录**——会检查 `MCP/Abaqus*` 和它的 `.venv` 是否就位；
3. **SolidWorks MCP 的目录**——没有它也能求解，只是不能用页面建模；
4. 最后发一个最小的真实请求，确认端点通。

答案写进仓库根目录的 `config.local.json`（已在 `.gitignore` 里，**不会被提交**）。
某一项没通过检查就**不会被保存**，改对后再跑一次即可。

不想用向导也可以：

```bat
python configure.py --check          rem 只看当前配置了什么
python configure.py --check --test   rem 顺便测一次端点
python configure.py --show-template  rem 打印空白模板，自己手写
python configure.py --reset          rem 忘掉所有配置
```

**优先级**（从高到低）：页面里的「模型设置」 > 真实环境变量 > `config.local.json` >
代码里的默认值。也就是说，临时换一个端点用环境变量即可，不必改文件；
页面里点过「保存」的那份优先于一切，因为它只在你亲手保存时才存在。

### 启动前自检

```bat
python runs/doctor.py
```

不联网、不开任何 CAD/CAE，额外通过限时子进程检查 OCCT 本地库加载，逐项报告：依赖包、LLM 端点、Key、两个 MCP 服务器与各自的 venv、
求解开关。缺的每一项后面都跟着**可以直接照做的一行命令**。

**`FAIL` 是阻塞，`warn` 不是。** 没有 SolidWorks MCP 时，求解流水线照常工作，只是不能用页面建模——
所以它是 `warn`。这个区分是刻意的。

`start.cmd` 每次启动前都会自动跑一遍自检。不带 `--trusted-local` 时，Web 建模及求解启动请求被拒绝。仅在专用、低权限、可信的本机环境审阅 [SECURITY.md](SECURITY.md) 后使用该参数。

---

## 页面上做什么

浏览器打开 `http://127.0.0.1:8756`（端口被占用时会自动往上找）。

1. 输入一句中文，例如 `建一块 200×150×20 的平板，中心在原点，底面在 z=0`。
2. **确认卡**列出：这一轮要建的模型、它理解成的完整需求（含每个数字）、体积闸门、完整的步骤与代码。
   浏览器操作必须经明确授权；授权后生成的代码以本地账号权限执行，并非安全沙箱。
3. 在模型设置中打开「求解」，可输入例如：`建一个 40×20×10 mm 长方体，材料为通用铝，沿全局 X 轴 xmin 面全固定，xmax 面施加 2 MPa 均布压强，网格种子 2 mm，C3D10`。建模完成后另行提取仿真参数，显示确认卡；必须授权工况才会连接 Abaqus；导入和准备完成后还需核对实际选区，确认才提交作业（压力网格研究逐档确认）。未指定的字段以 `defaults` 显示为建议值，不能直接视为用户需求。拒绝或取消求解不删除已经建好的零件。压力工况的收敛选项可运行多档网格（力工况暂不支持），不能将曲线自动视为收敛证据。
4. 工况以 N–mm–MPa–tonne 为统一单位，预设通用钢、通用铝仅为示例参数；指定牌号时需提供材料常数。完整限制、参数契约见 [docs/simulation_contract.md](docs/simulation_contract.md)，Windows 八个实机验收案例和命令见 [benchmarks/cae/README.md](benchmarks/cae/README.md)。
5. 刷新页面不会丢：每一轮的证据、曲线、判定都从会话目录读回来。
6. 右上角「⚙ 模型」可以临时换端点、模型名、Key，以及思考开关（默认关：实测打开会让困难句子变慢且变空）。

不需要 SolidWorks 也能单独验证求解段——给它一个 STEP，无 LLM、无网页：

```bat
sh runs/run_probe.sh runs/probe_solve_stage.py path/to/one.step
```

---

## 正确性怎么保证

**执行结果由独立的程序校验；这些检查是必要条件，不构成几何或物理正确性的充分证明。** 模型的每一轮都必须声明它期望的体积，SolidWorks 实测之后，
闸门拿两个数字比对，对不上就不导出、退回重问。除体积之外还有：

| 闸门 | 拦住的是什么 |
|---|---|
| **包围盒** | 体积对而形状错：零件横过来了、起始偏移没生效 |
| **单一实体** | 当前单实体求解流程不处理多体连接与接触 |
| **切除方向** | 「只减材料」的回合体积没变小，即刀具切进了空气 |
| **单元族** | 请求 C3D10 却得到 C3D4——绝不「差不多就收」 |
| **网格体积 / 受载面积** | 网格没盖住实体，或压力落在了错误的面上 |
| **力平衡** | 比较反力与预期载荷合力；不能单独确定受载面位置或证明工况正确 |

单元类型是从 ODB 的 `elem.type` **数出来**的，不是回显请求；网格体积是对 ODB 里的单元
求和，不是 `part.getVolume()`（后者是几何体积，换种子不变）。

验证规则参考历史执行失败案例；已有证据见 `knowledge/`；历史实机运行产物（探针日志、会话目录、ODB/DAT/STA）**未随包分发**，对应引用标为 `historical_unreleased`。

---

## CAD/CAE 交接验证（4.2）

全量重建、增量执行与旧配方导出共用独立 STEP 验证器：先以唯一文件名导出，Agent 启动限时的 OCCT 子进程读取原始字节并按毫米转换 B-Rep，验证形体有效、单实体、体积（0.5%）、包围盒（0.6 mm）、表面积（0.5%）和质心（0.6 mm）。随后重新检查源文档身份、清单及几何，再保存原生文件；正式 STEP 只在通过所有检查后发布。主链路进入求解前核查暂存 STEP 和正式 STEP 的 SHA-256；Abaqus 导入后在划网格前复核单元区域数量、体积及包围盒。依赖缺失、超时、文件变化、验证失败均拒绝交付本轮产物。旧 STEP 保留但不能作为本轮结果。原生文件替换前保留备份，两个文件并非原子事务。上述整体量不能证明任意几何拓扑完全一致。

活动文档属性直接读取，不调用返回的 COM 文档代理；用实时文档清单中唯一的标题和完整路径（未保存文档路径为空）交叉核查身份。激活必须由实际 ActiveDoc 验证；独立验证不打开 SolidWorks 文档。原生保存前重新核对源身份、清单及几何。身份不明确时拒绝导出。此机制要求操作期间不并发重命名、关闭或替换文档。详见 [4.3 审查记录](docs/stage4_3_review.md)。

取消依据实测体积自动调整已批准闸门的逻辑；用户仍可主动批注修改需求。跨会话的“与 G01 相同”尚不支持可靠的别名解析，需要给出绝对坐标等明确参数。新会话使用唯一原生零件文件名，原有会话文件名兼容。详见 [4.1 审查记录](docs/stage4_1_review.md)。

## 验证这套代码

```bat
python runs/_all_suites.py                       rem 统一离线测试入口，非零表示失败
sh runs/run_probe.sh runs/batch/run_cases.py --list
sh runs/run_probe.sh runs/batch/run_cases.py --family holes
sh runs/run_probe.sh runs/batch/classify_run.py --run <run_id>   rem 每个红归类成 CODE/RULE/MODEL/ENV
sh runs/run_probe.sh runs/batch/trend.py         rem 逐轮趋势，网关故障与真红分开
```

`runs/run_probe.sh` 会自己找一个装了依赖的解释器（`CAE_AGENT_PY` → 本仓库 `.venv` →
Abaqus MCP 的 venv → PATH），找不到就打印该执行的安装命令，而不是二十行之后的 ImportError。

离线单测覆盖的是**纯逻辑**：闸门、步骤校验、提示词组装、批量分类器、求解段的算术。
它们不需要 SolidWorks、Abaqus 或 LLM 网络请求，但需要安装 requirements.txt 并配置独立 STEP 验证器（requirements-step.txt）。
CI（`.github/workflows/offline-suites.yml`）在 Windows runner 上每 push 跑一遍。

**102 例的回归题库**在 `cases/`（222 轮、6 个族），通过页面自己的 HTTP 路由驱动，
不是绕过页面直接调执行器——这是有意的：要验的就是用户真正走的那条路。

本发行包已按 [docs/publication_policy.md](docs/publication_policy.md) 完成筛选：移除了原始知识失败与运行日志、实机会话目录与开发探针，保留知识条目、题库与测试夹具；证据路径缺失处标为 `historical_unreleased`，不伪造路径或结论。历史 `artifacts_index.json` 记录原始运行产物，并不等于本发行包的文件清单——发行清单以包内 `RELEASE_SHA256SUMS` 为准。原始 14 次工具调用的回放日志未包含在发行包内；统一测试入口会显式报告该项跳过，单独运行 `python agent/harness_redteam.py` 仍要求该日志。

---

## 知识库

模型不是靠"聪明"建对的，是靠一份随时更新的契约和实测事实：

| 文件 | 内容 | 谁读 |
|---|---|---|
| `knowledge/script_manual.md` | 建模契约：输出格式、MCP 工具、COM 接口、各类几何的写法 | 规划模型（每轮） |
| `knowledge/facts.json` | **实测事实库**，83 条，每条带证据路径与"该改用什么" | 检索后注入提示词 |
| `knowledge/capability_matrix.md` | 能力表：操作 × 状态（可用 / 几何替代 / 不可用 / 未测）× 证据 | 人 + 生成文档 |
| `knowledge/script_samples.json` | 验证过的配方，按关键词检索 | 规划模型（按需） |
| `knowledge/failure_rules.json` | 7 条通用失败预防规则 | 规划模型 |
| `knowledge/script_failures.jsonl` | 本机新增失败记录（不随包分发、不提交 Git；本包中不存在此文件） | 规划模型（按需） |

`knowledge/facts.json` 的规则写在文件自己的 `_rules` 里：**只收实测过的**，要有一次真机复现或包内可查的证据；
一条只讲一件事；API 名、参数个数、返回值形状必须写具体。`agent/knowledge_selftest.py` 会检查
"每条事实引用的证据路径是否存在"和"知识库是否自相矛盾"。公开包里历史实机产物不随包分发，所以证据字段要么指向包内确实存在的文件，要么明写“未随公开包分发”——不伪造路径，也不删掉结论。

---

## 目录结构

```
start.cmd                 一键启动：找解释器 → 自检 → 开页面
configure.py              配置向导（写 config.local.json，唯一要你填的东西）
requirements.txt          本仓库自己的依赖（两个 MCP 服务器各自独立）
agent/                    Agent 本体
  cae_agent.py              主循环：LLM ↔ MCP 工具 ↔ Abaqus 内核；配置加载
  sw_planner.py             一句中文 → 建模计划（脚本模式 / 原语模式）
  sw_script.py              步骤表校验 → 驱动 → 量测 → 闸门
  sw_session.py             会话状态：步骤树 + 三道闸门
  sw_rebuild.py             整树重放、导出、STEP 校验
  sw_incr.py                增量执行（只做这一轮的改动，失败退回整树重放）
  solve_stage.py            STEP → Abaqus → 网格 → 求解 → ODB
  simulation_spec.py        工况数据契约、LLM 参数提取、单位及范围校验
  harness.py                五道闸门：参数 / 权限 / 超时 / 结果精简 / 审计
  doctor.py                 环境自检
  config_file.py            config.local.json 的读取与注入
webui/                    网页（Starlette + SSE）
  server.py / runner.py     路由与运行管理
  static/                   页面本体（无 CDN、无第三方 JS）
knowledge/                上面那张表
cases/                    102 例回归题库（6 个族）
runs/                    离线测试入口、诊断脚本与测试所需的夹具（历史实机运行产物不随包分发）
scripts/                  能力漂移检查、结果提取、可复现比对
```

---

## 已知限制

- 操作员报告已通过指定压力、顶点集中力、平面/曲面均布合力及显式坐标分布式参考点基准；不代表任意方向、几何或所有耦合模式已实机验证。自动形心参考点暂不支持，删除特征可能回退到全量重建；压力端到端一项因工况提取失败而未提交求解。暂不支持无耦合的任意内部点力、曲面压力、全孔壁自动识别、弯矩、接触、非线性及热/动态工况。
- **只支持 Windows**，且需要一个已授权的 SolidWorks 与 Abaqus。
- **一次一个**：SolidWorks 是单实例桌面程序，两个建模回合不能并发；求解同理（共享一个 CAE 内核）。
- **模型会犯错**：历史开发记录曾报告最好一轮 65/102 通过；当前发行包缺少该轮完整汇总，无法独立复核此数字。错误有具体模式（例如把圆柱画在上视基准面再拉伸，
  轴向会变成 Y），每一条都写进了 `knowledge/facts.json` 并按规划流程使用——但没有任何保证说它不会错。
- **会受网络影响**：批量跑时网关故障与零件失败分开计数（`env_error`），应与建模失败分开统计。
- **当前求解流程对部分带空腔的 STEP 不支持**：在 Abaqus 2020 上六条路线都试过，求解段会如实拒绝并附上实测数字。
- **网格不一定能分辨壁厚**：种子比壁厚粗时（64 件里 30 件）证据会记下这件事，而不是假装收敛了。

---

## 许可

本仓库代码 MIT，见 [`LICENSE`](LICENSE)。两个 MCP 服务器是各自作者的 MIT 项目，
版权与许可随它们自己的 `LICENSE`。
