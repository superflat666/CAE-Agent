# 案例表（cases/）

一个案例 = 一个 JSON 文件。跑例器在 `runs/batch/`，**断言逻辑在代码里，案例只声明期望**。

```
cases/
  _schema.json        字段表（被 selftest 读，改字段先改它）
  families.json       能力族：id / 名字 / 顺序 / 对应能力表章节
  base-solid/         一族一个目录；案例文件所在目录必须等于它的 family
  holes/
  revolve/
  thin-wall/
  frame/
  rib-fillet/
```

## 加一个案例

1. 选族目录，起个名字：`C0NN_<样本id>.json`（`C0NN` 全局唯一）
2. 写 `turns[]`：**一句话一轮**，按顺序跑在同一个会话里
3. 给每轮写 `expect`（可以留空 = 只记录不判定）

```jsonc
{
 "id": "C010", "family": "holes", "ref": "SC-004",
 "why": "为什么这条值得跑（一句话，报告里会显示）",
 "cites": ["SC-004", "SW-052"],
 "verified_on": "SW 2025 / 2026-11-11（真机上量过才写）",
 "turns": [
  {"sentence": "建一个 40×20×10 的方块，中心在 x=10",
   "expect": {"volume_mm3": 8000.0, "bbox_mm": [-10,-10,0,30,10,10],
              "exec": "replay", "status": "built"}},
  {"sentence": "把那个方块改成 60 长",
   "expect": {"volume_mm3": 12000.0, "exec": "incr"}}
 ]
}
```

### `expect` 的每个键

| 键 | 含义 |
|---|---|
| `volume_mm3` | 期望体积；可以写 `"=8000 - pi*8**2*10"`（AST 白名单求值，只能用 `pi/min/max/abs/round/len/float/int` 以及 `sqrt/sin/cos/tan/asin/acos/atan/atan2/degrees/radians`） |
| `tol_pct` | 体积容差，默认 0.5%（与服务端闸门一致） |
| `bbox_mm` / `bbox_tol_mm` | 包围盒，抓"体积对但形状不对"；默认容差 1.0 mm |
| `bodies` | 期望实体数；**不写也默认断言 1**（单实体红线） |
| `exec` | `incr` / `replay` / `either`（默认）。**这是最重要的一条** |
| `allow_fallback` | 允许这一轮退回全量（仍须体积对）；默认 false |
| `status` | `built` / `imported` / `clarify` / `gap` / `chat` / `refused` |
| `intent` | 规划意图（`build` / `gap` / `clarify` / `chat` / `save_as`） |
| `steps_min` / `steps_max` | 步骤表长度范围（编辑句有实测波动，别写死相等） |
| `changed_min` | 这一轮至少改动了几步（抓"什么都没改"） |

整个 `expect` 省略或写 `null` = **只记录不判定**：跑、进报告、但永远不会把一批标红。
用来先看清行为，再决定判据。

### 为什么 `exec` 一定要断言

答案对、走慢路径，在数字上看起来完美。2026-11-17 那一夜就是这样漏了整整一晚：
三个形状每轮白白多做 10~12 s 的废功，没人发现。所以：

- `"exec": "incr"` —— 必须走增量，静默退回算**失败**；
- `"exec": "replay"` —— 首轮，或整件变换这种注定全量的轮次；
- `"exec": "either"` —— 还没想清楚时用这个，先收集数据。

### 已知问题怎么写

修不了、但确认是**模型/规划层**的问题（不是执行器），写在案例顶层的
`"known_issue": "..."` 里，说明实测日期与 run id。案例保持红色 —— 红着才有价值，
不要为了变绿去放宽期望。

## 校验与运行

```bat
rem 离线校验整张表（不碰 SolidWorks）
sh runs/run_probe.sh runs/batch/selftest_batch.py

rem 看表
sh runs/run_probe.sh runs/batch/run_cases.py --list

rem 只跑一族 / 只跑几个 / 续跑
sh runs/run_probe.sh runs/batch/run_cases.py --family holes
sh runs/run_probe.sh runs/batch/run_cases.py --only C002,C003
sh runs/run_probe.sh runs/batch/run_cases.py --resume 20261117_171011
```

产物在 `runs/batch/out/<run_id>/`：`REPORT.md`（人读）、`results.json`、
`cases.jsonl`（逐例追加，崩溃也不丢已完成的）、`sessions/`（本次运行自己的会话）。

## 一条经验（第一次真机批跑换来的）

**句子写错会让案例假红。** C001 第 3 轮本来要"接一段 60mm 宽的块、与第一块重叠
10mm 连成一体"，我写成了"复制一个、间距 50"，模型照字面放到 x 30..90，得到两个
实体，被单实体红线拒绝 —— 那是**句子**的错，不是执行器的错。
写案例时把**重叠/相接**讲清楚，别指望模型猜。
