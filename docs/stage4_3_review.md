# Stage 4.3 — 独立 STEP 验证与交付可靠性审查

## 目标与结论

替换 SolidWorks `LoadFile4` 回读，不再追查第三方 MCP/COM 内部故障。本版本解除该接口依赖；尚不能宣称 Windows 实机闭环通过，更不是已公开发布的 V1.0。Stage 4.2 基线 ZIP SHA-256 `c1f773d10beb29a24c81dd621cf57a3a6db3c3a4beaed13a2befa4d67994a420`，541 文件、540 条清单，全部校验匹配。

## 实现

1. `agent/step_verify_worker.py`：固定代码、独立进程、从内存读取精确 STEP 字节（SHA-256 绑定，不依赖 Windows 文件名编码），用 OCCT 7.9.3.1.1 Python 发行包转换毫米 B-Rep，要求根转移成功、形体有效、单实体且无游离非实体顶层几何；测量体积、表面积、质心、精确包围盒和面数。
2. `agent/step_handover.py`：宿主以参数列表启动 worker，不经 shell、不调用 LLM，验证超时 120 s、探测超时 30 s。解析结构化返回，拒绝错误退出、缺失证据、哈希变化和几何差异。原容差不变：相对体积、面积 0.5%，包围盒及质心各坐标 0.6 mm。声明实体数检查保留。绝不在失败时退回无验证模式。
3. `sw_rebuild.py`、`sw_incr.py`、`cad_stage.py` 共用三段编排：MCP 导出唯一暂存 STEP 并测量源 → 宿主独立验证 → MCP 再核对源身份、活动文档、清单、目标文件身份、源几何和暂存 SHA-256，保存原生文件。原生保存失败直接拒绝，不再对未知状态做完整导出重试；此前无实体 STEP 的一次有限重试保留。正式 STEP 发布前再次复制及校验 SHA-256，使用原子替换；旧正式 STEP 保留，但不得被认作失败轮次成果。原生备份仍保留，两个文件不是跨文件原子事务。`restored=true` 是兼容字段，现表示源文档保持活动、未因验证发生导入/关闭，不是执行了回读恢复。
4. `setup-step.cmd`、`requirements-step.txt`：独立 `.venv-step` 环境，推荐 CPython 3.13 x64，固定 `cadquery-ocp==7.9.3.1.1`。可用 `CAE_AGENT_STEP_PY` 显式指定独立解释器。Doctor 探测真实 OCCT 模块加载；缺失时不给 CAD ready。保留 Agent host、SolidWorks MCP、Abaqus MCP 和 Abaqus 内核原有环境。Windows 对应 OCP 和其依赖 VTK 的预编译轮子存在，未在本环境实际安装 Windows 轮子。
5. `step_handover_selftest.py` 生成真实 OCP 长方体/带孔板/多实体/曲面 STEP，执行生产 worker 与实际生成的 COM chunk（COM 模拟）。原有编排测试使用显式 worker mock，因为历史文本样本不是合法完整 B-Rep。测试保留错误几何、活动文档和哈希拒绝，新增文档在分段间变化、worker 失败和文件被篡改等检查。原先 PRT 返回失败后重试的断言改为更严格的单次拒绝；没有降低几何或授权验收标准。
6. 中英文 README、变更记录、依赖说明和 Windows CI 同步。CI 采用 Python 3.13 及独立验证依赖；修正 doctor 文本+JSON 输出的解析。专项测试套件超时上限 300 s（其余 120 s 不变）。

## 实际文件验证（Linux CPython 3.13.5 / OCP 7.9.3.1）

| 文件 | 字节数 | OCCT | 实体/面 | 体积 mm³ | 表面积 mm² | 与预期比较 |
|---|---:|---|---|---:|---:|---|
| run03 旧 STEP | 15983 | 有效 | 1 / 6 | 8000 | 2800 | PASS |
| DIAG-HANDOVER-01 新 STEP（曾 COM 导入失败） | 15897 | 有效 | 1 / 6 | 8000 | 2800 | PASS |
| run01 错误 G02 STEP | 15811 | 有效但错误 | 1 / 6 | 8000 | 2800 | REFUSED：预期 7497.345175 mm³，体积误差约 6.70% |

三个文件的包围盒均 [0,0,0,40,20,10] mm、质心均 [20,10,5] mm（数值舍入）。前两份 SHA-256 分别 `b62f3dd03509f1df90806a994bcc65ee74bc0a2ae3b429864da12180ce371443`、`9f73c542572cf1c8896f9d0a1335b52f3177a8bbb83323aa857114ce69effa27`。G02 错误样本来自用户已有证据包的脱敏 STEP。实际用户 STEP 不作为新发行测试夹具加入包；测试实时生成无私有数据的等价几何。

## 自检结果

- 全套入口 45 套：39 套成功退出，6 套被本地缺失 `mcp` 阻塞（harness_redteam、workflow_selftest、selftest_env_needles、selftest_exc_text、selftest_slow_notice、selftest_web）。历史回放原始档案缺失的 SKIP 仍显式记录，不算验证通过。未通过套件不宣称 PASS。
- 在最终补充 `native_saved` 发布标志和原生保存证据后重新运行直接相关套件：STEP 专项 21/21、全量重建 81/81、CAD 99/99、增量 46/46；全部成功。全套入口此前完成，不将最终专项重跑等同于最终 Windows 全套通过。
- 独立 OCCT 真实文件测试与 B-Rep 回归为实际运行；SolidWorks COM 交互回归为模拟。Windows 安装、真实 COM 分段调用、Abaqus 导入及求解没有在 Linux 执行。
- 未改模型提示词、模型设置、知识库、求解器及三次人工审批机制。原有商业软件和 MCP 源码未动。整体几何量与 B-Rep 有效性不证明任意形状、孔位置和拓扑完全等价；具体特征与工程物理仍由人工和后续 Abaqus 验收检查。串行运行，禁止用户同时改动活动 CAD 文档。暂存文件与原生文件不是跨文件原子事务。旧非交互式工作流仍按原有缓存及后续验证约定运行；本次未重构该路径。

## 上线导向自检

| 检查 | 结论 |
|---|---|
| 是否直接服务 GitHub 上线 | 是：移除长期阻塞的 COM 回读依赖，补齐安装和错误诊断 |
| 是否存在更简单的可靠方案 | 独立内核已通过真实问题文件，停止 COM 诊断；不增加第二种回读方案 |
| 是否绕死 | 否：结束 H01–H04、asyncio、COM 套间等追查；直接进入 Windows CAD/CAE 批量验收 |
| 质量与证据 | 代码、依赖、文档同步；真实实机和模拟状态明确区分 |
| 是否越界或对模型打补丁 | 否；不修改模型、商业软件、知识或求解契约 |
| 上线下一步 | 安装独立验证器 → 核心 CAD 和 Abaqus 闭环 → Claude 风格前端 → 发行审查、双语文档、GitHub V1.0 |

仍待 Windows 实机验证；历史材料与知识条目尚需公开审查。本 ZIP 不是可直接公开的发行包。
