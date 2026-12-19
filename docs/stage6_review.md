# CAE Agent · Stage 6 前端产品化交付报告

## 结论

Stage 6 前端改造及定向离线验证完成，进入 Windows 最终集成抽验和发行审查。不是正式公开发行包，也不宣称本版已完成新的真实 SolidWorks/Abaqus 求解。基线为 Stage 4.4 review ZIP，SHA-256 `06d91ec75fdde5237d0bab251d7e1c351a8b23c25e00cb3db8a99dc1628aed69`，与操作员此前提供的实机版本一致。

## 界面与交互

- 默认暖白配色、自有立方体标识、系统字体栈、居中对话、左侧会话栏、可折叠右侧零件详情、底部一体化输入区；深色模式和窄屏布局。
- 首页示例只填入输入框，不自动执行。配置、历史会话、CAD-only / CAD+CAE、单元类型等现有能力保留。
- CAD 计划、工况、实际选区三道授权保留；工况/选区字段结构化呈现，并可展开原始 JSON。结果展示位移、应力、反力及验证指标。
- 单次发送与审批锁、执行期间会话切换保护、事件序号去重、断线提示及恢复；`sw.done` 不作为全流程终点，`sw.finished` 才结束本轮。失败不被后续通用结束事件误报成功。
- 默认启动不主动探测 SolidWorks；显式状态探测仍可用。原有 `/legacy` 页面保留并统一部分视觉样式。
- 沿用原生 HTML/CSS/JS，不增加前端运行时依赖或复制第三方品牌字体。主界面保留原有计划/消息渲染方式，不宣称新增通用 Markdown 渲染器。

## 后端冻结及边界

- BUG-04：保留全量重建安全回退；不再修改增量删除。
- BUG-05：保持 Stage 4.4 修复。
- BUG-06：唯一生产后端变更为 `agent/simulation_spec.py`，明确拒绝自动 `face_centroid`，保留显式全局坐标 RP；同步能力合同和抽取词表，不进行模型针对性调优。显式坐标分布式耦合实机证据来自 Stage 4.4 操作员报告；不将运动学耦合离线测试宣传为实机通过。
- P01 自然语言工况提取失败保持原记录，严格校验不放宽。
- 未变更 SolidWorks COM、STEP 独立校验、Abaqus 执行内核、服务器路由和生产授权机制。测试批量委托不成为默认授权行为。

## 验证结果

| 检查 | 结果 |
|---|---|
| Chromium 实际页面渲染 + 页面内 API/EventSource 模拟 | 14/14 PASS |
| reference_force_selftest | 8/8 PASS |
| force_regions_selftest | 11/11 PASS |
| simulation_spec_selftest | 10/10 PASS |
| validate_cae_benchmark_selftest | 2/2 PASS |
| model.js 语法检查 | PASS |
| 真实本地 HTTP/SSE 浏览器链路 | BLOCKED（当前浏览器环境 ERR_BLOCKED_BY_ADMINISTRATOR） |
| 新版本 Windows / SW / Abaqus 真实联调 | NOT_RUN |

Chromium 的 14 项包括欢迎页与无自动 SW 探测、主题、侧栏、示例和配置、不重复发送/CAD 审批/会话锁、模拟断线续接和重复事件、三道审批各一次/结果、历史恢复、拒绝、取消、求解失败、1024 与窄屏、旧页导航及无未捕获页面错误。截图均为实际 Chromium 渲染，业务数据为固定测试样本，不是新增实机结果。全页重载时恢复正在进行中的实时回合未单独验收。未执行完整离线总套件：当前环境缺少 MCP 和 SSE 服务依赖；不将定向 31 项等同全量测试。

浏览器测试为可选开发工具，未接入默认离线套件；安装 Playwright 及 Chromium 后可运行：

```
python scripts/webui_dom_check.py --out <new-output-directory>
python scripts/webui_browser_check.py --out <new-output-directory>
```

前者为页面内模拟，后者为本地 HTTP/SSE fixture；后者在本环境未通过浏览器网络限制，仍待目标机验证。可用 `--chromium` 指定浏览器路径。

## 修改清单

- 前端：`webui/static/model.html`, `model.js`, `index.html`, 新增 `workspace.css`。
- 后端边界：`agent/simulation_spec.py`。
- 测试：`agent/reference_force_selftest.py`, `agent/force_regions_selftest.py`, `scripts/validate_cae_benchmark_selftest.py`, 新增 `scripts/webui_dom_check.py`, `scripts/webui_browser_check.py`。
- 文档：`README.md`, `README_zh.md`, `docs/simulation_contract.md`, 新增本报告 `docs/stage6_review.md`。
- `RELEASE_SHA256SUMS` 按新源码重新生成。原基线文件无删除；旧 release 未触碰。

## Windows 最终集成抽验（一次性阶段任务）

1. 新目录解压，不覆盖 Stage 4.4，确认 8756 未被占用。复用已有 Abaqus MCP Python、OCCT Python 和私有配置路径（使用 `CAE_AGENT_PY`、`CAE_AGENT_STEP_PY`、`CAE_AGENT_CONFIG_FILE` 环境变量）；将 `CAE_AGENT_SW_SESSIONS` 指向新空目录。不要把密钥复制进发行包。
2. 用原 `start.cmd --trusted-local` 启动；打开 `http://127.0.0.1:8756/`。核验实际浏览器页面、主题、会话、配置、事件重连和审批；如果已有 Playwright 环境，可顺带运行 HTTP fixture 检查。
3. 仅选一条已通过的 F01 进行完整 UI 联调，三张卡按真实 UI 审批，确认建模后仍接收求解事件、最终 ODB/反力可见，不重复提交。失败记录具体原因，仅处理真正发行阻塞项，不重跑八项 P3 或六项 P4。
4. 正常停止归属明确的服务。汇总截图、浏览器控制台、终态事件及问题，一次性报告。之后进入双语文档终审、发行包清理与 GitHub 正式发布。不要修改或重建旧 release。

## 防绕死自检

前端直接推进上线；复用现有架构；未重复 COM/STEP/真实求解验收；未调优 DeepSeek；未增加无关功能；已实施可重复的定向测试；未假报实机结果。当前唯一剩余技术验收是目标 Windows 环境最终集成抽验，随后发行审查。
