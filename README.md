# 见微研判 · 证据驱动的舆情研判与风险预警工作台

一条消费者报告提到了某款充电宝，同品牌也发布过召回公告。两份材料是否指向**同一型号**？在分析当日，公告是否**已经公开**？见微研判让分析员按研究对象和时间窗核对原始材料，把判断、证据 ID 和当时的报告版本一起保存。审核员可以打开具体证据，再决定批准、驳回或跟踪预警回执。

项目在「尚舆」研究系统基础上独立二次开发。本仓库发布新增的 FastAPI 工作台、Vue 客户端、证据问答与审核、任务和预警组件，以及从研究服务抽出的 LangGraph 检查点与 Host 章节存储模块。本地工作台使用 SQLite 和冻结材料即可运行。完整研究环境的双侧检索、模型裁决和报告生成通过可选 HTTP 服务接入。[研究服务适配器](backend/app/workbench/core_bridge.py)

![A1263 事件工作台，展示公开证据与待审核报告](docs/workbench-preview.png)

## 从材料到报告

| 环节 | 读者可以核对的行为 |
| --- | --- |
| 取证 | 按工作区、对象、主题和公开日期组织资料，区分官方公告与公众陈述。PDF 证据保留原件、物理页和引用片段。 |
| 研判与追问 | 提交任务时冻结证据，把报告结论关联到证据 ID。切换历史版本或追问上一条引用，可以核对当时使用的材料。 |
| 审核与预警 | 分析员提交，审核员批准或驳回。业务状态与待投递预警在同一事务写入。启用 Kafka 后，中继按 Outbox 投递，收件端据记录去重。 |
| 多实例进度 | Worker 在事务内领取任务，在事务外执行，提交时校验租约。Redis Streams 在 API 实例间传递进度，浏览器通过 SSE 接收更新。 |

原研究服务由 Insight 和 Media 分别检索归档资料与公开报道，Host 按事件背景、传播热度、公众观点、群体差异和深层影响五个维度汇合两侧章节。本次二开为取证增加了**审核后续跑**与**从历史检查点分支**，为 Host 增加了已到章节及裁决的持久化。下方独立示例用固定证据演示恢复行为。完整研究环境的实测范围另见评测记录。[检查点模块](research/checkpoints.py) · [章节存储](research/chapter_store.py) · [评测记录](docs/evaluation.md)

## 本地运行

需要 Python 3.11 或 3.12、Node.js 22 和 npm。默认演示使用仓库中的 CPSC 样本，安装依赖后可离线运行。以下 PowerShell 命令从仓库根目录执行。[样本来源](data/README.md)

**1. 启动 API。** 创建两个临时令牌，分别供浏览器以分析员和审核员身份登录。终端输出的令牌仅用于本次本地演示。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements-workbench.txt
$env:SHANGYU_ANALYST_TOKEN = [guid]::NewGuid().ToString('N')
$env:SHANGYU_REVIEWER_TOKEN = [guid]::NewGuid().ToString('N')
Write-Output "分析员 $env:SHANGYU_ANALYST_TOKEN"
Write-Output "审核员 $env:SHANGYU_REVIEWER_TOKEN"
.\.venv\Scripts\python.exe -m uvicorn workbench_main:app --app-dir backend --host 127.0.0.1 --port 8770
```

**2. 启动工作台。** 在第二个终端运行以下命令，然后打开 [本地工作台](http://127.0.0.1:3000)。

```bash
cd frontend
npm ci
npm run dev
```

**3. 跑通一次审核。** 用分析员令牌登录，点击“导入 CPSC 样例”，使用默认对象 `A1263` 创建事件并提交研判。打开报告中的证据，核对公告 25-338 对应的型号和公开日期。切换到审核员令牌，打开同一事件和报告，填写理由再批准或驳回。默认数据和报告保存在 `var/workbench/`。[API 文档](http://127.0.0.1:8770/docs)

## 验证与评测

使用同一 Python 环境运行工作台测试，以及独立的 LangGraph 证据恢复示例。

```powershell
.\.venv\Scripts\python.exe -m pip install -r backend/requirements-dev.txt -r research/requirements.txt
.\.venv\Scripts\python.exe -m pytest -o pythonpath=backend -q tests
.\.venv\Scripts\python.exe research/replay.py
.\.venv\Scripts\python.exe -m unittest discover -s research -p "test_chapter_store.py"
```

| 评测 | 实际观察 |
| --- | --- |
| H20 专题固定证据回归 | Media 首轮检索 5 次。两次服务进程重启与一次证据复用分支合计新增 0 次检索，主动重新取证的分支新增 5 次。 |
| 双 API、双 Worker，每组 12 个任务 | 从 250 ms 轮询切换到 SSE 后，MySQL 任务状态查询从 219 次降到 36 次（−83.6%），客户端观察到终态的中位耗时均约 5.62 秒。 |
| 33 份公开 PDF，832 页，253 道题 | 收紧检索条件后，缺证题正确拒答从 2/53 提高到 45/53，可答题首条引用命中从 56/200 降到 18/200。换用解析器时，这两项汇总值相同。 |

逐题表包含四组解析器与检索器交叉实验的 1,012 行评分，可按实验分组重算。H20 的原服务进程回归、仓库里的单章固定材料示例和多实例负载对照各有独立的测试条件。[评测方法与评分数据](docs/evaluation.md)

## 代码与许可

- 工作台 API、Worker 和预警服务位于 [backend](backend)。选配服务通过环境变量接入。[配置模板](backend/.env.example)
- 浏览器客户端位于 [frontend](frontend)，可运行 `npm run build` 生成静态文件。
- 取证恢复与章节持久化位于 [research](research)。示例使用本地固定材料，检查点按任务与角色隔离。
- 本仓库发布的项目代码采用 MIT 许可。尚舆课程底座、第三方采集器及外部服务分别由其提供方分发。示例数据标明上游来源。[MIT 许可证](LICENSE) · [数据说明](data/README.md)
