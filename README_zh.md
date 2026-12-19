<h1 align="center">CAE Agent</h1>

<p align="center">用自然语言描述零件，在 <strong>SolidWorks</strong> 中建模，在 <strong>Abaqus</strong> 中完成线性静力分析。</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong> &nbsp; · &nbsp;
  <a href="#快速开始">快速开始</a> · <a href="docs/simulation_contract.md">仿真指南</a> · <a href="CHANGELOG.md">更新日志</a>
</p>

![带孔板从 CAD 实体到有限元网格的示意图，颜色不代表求解结果](docs/assets/cae-agent.webp)

CAE Agent 通过两个本地 MCP 服务连接大语言模型、SolidWorks 和 Abaqus。你可以通过多轮对话修改零件，导出 STEP 文件，或继续进行线性静力分析。建模方案、仿真工况和 Abaqus 实际选区均由你逐项确认。

## 示例 · 带孔板

新建任务，保持「求解」默认关闭。

> 建一个 40 × 20 × 10 mm 的长方体，两个对角顶点分别为 (0, 0, 0) 和 (40, 20, 10) mm。在 X = 20 mm、Y = 10 mm 处沿 Z 轴开一个直径 8 mm 的通孔。

**预期结果** · 单一实体，体积约为 **7,497.35 mm³**（8,000 − π × 4² × 10）。孔位还需单独核对，孔偏离中心时体积也可能不变。

## 快速开始

准备 Windows 10/11、Python 3.10+、用于 STEP 校验的 64 位 CPython 3.13，以及兼容 OpenAI 接口、支持工具调用的模型服务。[v1.0.0 实机测试](CHANGELOG.md)使用 Windows 10、已授权的 SolidWorks 2025 和 Abaqus/CAE 2020。

<details>
<summary><strong>1. 安装两个 MCP 服务</strong></summary>

分别克隆 [SolidWorks MCP](https://github.com/alisamsam/solidworks-mcp) 和 [CAE-Agent-Hub](https://github.com/Cai-aa/CAE-Agent-Hub)，在两个服务目录中各建一个虚拟环境。Abaqus 工作路径请只使用 ASCII 字符。

**SolidWorks MCP** · 在 `solidworks_mcp_server.py` 所在目录中执行以下命令。

```bat
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

**Abaqus MCP** · 在 [MCP/Abaqus（2020）](https://github.com/Cai-aa/CAE-Agent-Hub/tree/main/MCP/Abaqus（2020）) 目录中执行以下命令。

```bat
py -m venv .venv
.venv\Scripts\python -m pip install -e .
```

按照上游说明安装 Abaqus 插件。求解前，在 Abaqus/CAE 中选择 **Plug-ins → Abaqus MCP → Start Socket Bridge**。

</details>

**2. 在 Windows 命令提示符中配置 CAE Agent**

```bat
git clone https://github.com/superflat666/CAE-Agent.git
cd CAE-Agent
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
setup-step.cmd
.venv\Scripts\python configure.py
```

按提示填写模型接口地址、模型名、API Key 和两个仓库的路径。配置保存在 `config.local.json` 中，Git 默认忽略该文件。请勿分享其中的密钥。

**3. 启动本地工作台**

> [!WARNING]
> 启动前请阅读[安全说明](SECURITY.md)。生成的 Python/COM 脚本以当前账户权限运行，**没有沙箱隔离**。请使用专用的非管理员账户，只接入可信的模型服务，审核输入和代码，并将服务限制在本机。启动时若省略 `--trusted-local`，网页将拒绝执行建模和求解请求。

```bat
start.cmd --trusted-local
```

打开启动脚本输出的地址，通常为 `http://127.0.0.1:8756`。界面以中文为主，点击「新建任务」即可开始。

<details>
<summary>配置与启动自检</summary>

- `setup-step.cmd` 将 OCCT 安装到 `.venv-step`。若无法使用 `py -3.13`，可将 64 位 Python 3.13 解释器的完整路径传给脚本。已有独立校验环境时，可将 `CAE_AGENT_STEP_PY` 指向其解释器。校验器不可用时无法导出经校验的 STEP 文件。
- 模型配置的优先级从高到低依次为页面保存的设置、环境变量、`config.local.json`、内置默认值。
- `start.cmd` 启动时自动执行自检。下面第一条命令可单独运行离线自检，第二条会向模型服务发送一次测试请求。

```bat
.venv\Scripts\python runs\doctor.py
.venv\Scripts\python configure.py --check --test
```

</details>

## 从建模到求解

如需仿真，先打开「设置 → 求解」，再输入包含载荷与约束的需求。取消仿真后，已建好的零件仍会保留。

| 确认环节 | 需要核对的内容 | 确认后执行的操作 |
| --- | --- | --- |
| 建模方案 | 尺寸、特征顺序、生成的代码 | SolidWorks 建模，OCCT 独立校验 STEP 文件。 |
| 仿真工况 | 材料、单位、约束、载荷、网格及自动补全的默认值 | Abaqus 导入 STEP，检查几何，划分网格并选取区域。 |
| 实际选区 | Abaqus 选中的面、顶点或耦合区域 | Abaqus 提交求解作业。CAE Agent 读取 ODB，核对单元类型、网格体积与反力平衡。 |

修改零件时，[SolidWorks 执行器](agent/sw_incr.py)优先执行有变化的步骤，失败时可按完整方案重建。仿真阶段，大语言模型将[工况参数](agent/simulation_spec.py)提取为 JSON，[求解模块](agent/solve_stage.py)据此创建 Abaqus 作业。

[STEP 校验器](agent/step_handover.py)要求模型只含一个有效实体。与 SolidWorks 源模型相比，体积和表面积的相对误差均不得超过 **0.5%**，包围盒和质心各坐标的偏差不得超过 **0.6 mm**。任一检查失败，本轮 STEP 文件都不会传给 Abaqus。

### F01 · 悬臂梁端部受集中力

**新建任务**，选择「四面体10」（`C3D10`），关闭「收敛曲线」。

> 建一个通用钢长方体，坐标范围为 X = 0–40、Y = 0–20、Z = 0–10 mm。完全固定 X = 0 的端面，在顶点 (40, 20, 10) mm 处沿全局 −Y 方向施加 100 N 集中力。网格种子取 2 mm，使用 C3D10 单元，做单档线性静力分析。

| [Windows 实测记录](CHANGELOG.md) | 网格 | 最大位移 | 反力误差 |
| --- | --- | --- | --- |
| F01 | 6,917 个 C3D10 单元 | 0.00551 mm | 0.00019% |

顶点集中力会在加载点产生应力奇异性，峰值应力随网格尺寸变化，不能用于强度判定。[公开版本](docs/publication_policy.md)未附原始求解文件。

## 仿真范围

- **模型** · 单实体、各向同性、线弹性，单位制为 N、mm、MPa、吨。可使用通用钢或通用铝的示例参数，也可指定弹性模量、泊松比和密度。
- **载荷** · 压力工况要求两个相对端面垂直于同一坐标轴，一端固定，另一端施加均布压强。实验性功能包括顶点集中力、整面均布合力和参考点耦合加载，参考点需明确指定坐标。
- **网格** · 自动确定尺寸，或手动指定不小于 0.5 mm 的网格种子。支持 `C3D4`、`C3D10`、`C3D8R` 和 `C3D20R`。仅压力工况支持多档网格细化。
- **暂不支持** · 装配体、接触、多载荷同时施加、曲面压力、自动识别整圈孔壁、力矩、重力，以及非线性、动力学和热分析。

选区规则和默认值见[仿真参数说明](docs/simulation_contract.md)。载荷位置和网格收敛性仍需独立核查。

## 测试

[离线测试](.github/workflows/offline-suites.yml)无需启动 SolidWorks 和 Abaqus，也无需调用模型服务。

```bat
.venv\Scripts\python runs\_all_suites.py
```

[102 个 CAD 案例，共 222 轮交互](cases/) · [8 个 CAE 基准算例及 Windows 测试步骤](benchmarks/cae/README.md)

[MIT 许可证](LICENSE) · [第三方声明](THIRD_PARTY_NOTICES.md) · SolidWorks 和 Abaqus 需单独授权。
