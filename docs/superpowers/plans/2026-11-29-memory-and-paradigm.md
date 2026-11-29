# 分层记忆与工作范式 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** worker 按工单类型读到工作范式；属于长期项目的工单开工时带上项目档案摘要，收尾时由 ticketd 自动把本单决定 / 禁区 / 现状合并回档案。

**Architecture:** 新增两个纯标准库模块：`ticketd/paradigms.py`（范式库：索引进系统提示，按大类和关键词点名进任务卡），`ticketd/projects.py`（项目档案：md 文件是唯一数据源，按行解析、就地合并、可撤回）。接入点只有现有的几处：派单（`core.create_ticket` / `cli.cmd_new`）、任务卡（`worker.compose_card`）、worker 环境（`worker.worker_env`）、worker 侧汇报（`cli.main` 的 spool 分支）、收件（`core.add_report` / `core.ingest_spool`）、统计（`metrics.stats`）。

**Tech Stack:** Python 3.9 标准库，`unittest`，`tests/helpers.TicketdTestCase`，`tests/fakes/fake_claude.py`。

**Spec:** `docs/superpowers/specs/2026-11-29-memory-and-paradigm-design.md`

## Global Constraints

- ticketd 零依赖、Python 3.9（`/usr/bin/python3`）；macOS 和 Linux 都要能跑。本计划不碰平台分支文件（host / procs / perms / bridge / install.sh）。
- 全量测试：`/usr/bin/python3 -m unittest discover -s tests`。6 个查看真实进程的孤儿清理用例在沙箱里失败属环境限制。
- 行为以 `docs/spec.md` 为准：新增 §15「分层记忆与工作范式」；在 §5.1（派单）、§5.3（汇报）、§7.3（压缩保留要求）写「调整（2026-11-29）」。
- 新配置项 `TICKETD_PROJECTS` 加在 `ticketd/config.py`（经 `_env`），同步 `config.example.env` 和 README 配置表。
- 改了 `workspace/CLAUDE.md.tmpl` 就往 `workspace/CLAUDE.md.history` 追加旧版摘要（`tests/test_workspace.py` 会查）。
- 仓库公开：范式文档、测试、示例里只用 `ou_owner`、`oc_1`、`om_1`、`/tmp/...` 这类假值；每次提交前 `/usr/bin/python3 scripts/check_private.py`。
- 用户可见变化记进 `CHANGELOG.md` 的「## 未发布」。
- 提交作者用仓库已配置的身份，提交信息**不带任何 Claude / Co-Authored-By 署名行**。
- 档案是背景不是需求：所有注入任务卡的档案内容都以「背景，不是需求；和用户原话冲突时以原话为准」开头。
- 上限（本计划定的值）：范式索引 ≤ 1500 字节；任务卡里的档案摘要 ≤ 2048 字节；「项目现状」≤ 40 行；现状历史保留 5 版；结果.md 读取上限 256KB；整理提示阈值：有效决定 > 40 条或档案 > 32KB。

## Review Focus

1. **用户手改过档案**（删掉一个小节标题、在小节里写了自由文本、条目格式不标准）→ 合并不崩、不丢手写的行，缺的小节补在末尾。测试放在 Task 3。
2. **worker 控制的 `结果.md` 有问题**：不存在、超过 256KB、是指向别处的符号链接 → ticketd 安全地读（不跟随链接、限大小），记 `project_sections_missing`，不让收件失败。测试放在 Task 6。
3. **关键词太宽**（如「工具」）导致什么单都匹配上 → `project new` 拒绝少于 2 个字符的关键词；两个项目得分相同时不归属，只列候选。测试放在 Task 5。
4. **项目名带路径字符**（`../x`、`a/b`、`.hidden`）→ 拒绝。测试放在 Task 5。
5. **Codex 执行器**：任务卡的项目段、范式点名、`TICKETD_PROJECT_ARCHIVE` 环境变量和 worker 侧检查两种执行器一致。测试放在 Task 6。

---

### Task 1: 范式库和系统提示里的索引

**Files:**
- Create: `prompts/paradigms/change-grading.md`、`tdd.md`、`review.md`、`spec-first.md`、`privacy.md`、`handoff.md`、`honest-delivery.md`、`root-cause.md`、`fullstack-split.md`、`frontend-components.md`
- Create: `ticketd/paradigms.py`
- Modify: `ticketd/executors.py:199-204`（`prompt_text`）
- Test: `tests/test_paradigms.py`

**Interfaces:**
- Produces: `paradigms.Paradigm = NamedTuple(name: str, when: str, path: Path)`；`paradigms.load() -> List[Paradigm]`（随仓库的 `config.REPO/"prompts"/"paradigms"`，加上本机的 `config.home()/"paradigms"`，同名时本机覆盖）；`paradigms.index_text() -> str`；`paradigms.path_of(name: str) -> Optional[Path]`。

范式文档格式（每份几十行以内，通用表述，不含个人或公司信息）：

```
---
name: tdd
when: 中等以上的代码改动，动手写实现之前
---
（正文）
```

正文要点（来自设计 §5.1 和 §8）：
- `change-grading`：S 是小改（单文件、不改对外行为），过一遍自查清单就交付；M/L 先写测试，交付前起一个只读的独立审查子代理。改动级别写进 `结果.md`。
- `fullstack-split`：写小软件默认坚持前后端分离，用户说「随便写一个」也照样分。分离指代码结构：前端是能直接打开或静态部署的页面；后端是独立的接口层或数据层，有单独的目录和测试；两边只通过接口来往。不要求交付常驻服务；要真跑起来验证时，申请本机网络或沙箱外执行。用户明确拒绝时照做，并在 `结果.md` 的「本单决定」里记「用户要求不分离」。
- `frontend-components`：一个组件一个职责；数据获取和业务逻辑抽成独立函数或 hook，组件只管展示和交互；单个组件超过约 150 行或有 3 个以上独立职责就拆。
- 其余几份按设计 §5.1 列的流程范式写。

- [ ] **Step 1: 写失败的测试** `tests/test_paradigms.py`
  - `test_every_shipped_paradigm_has_name_and_when`：`load()` 返回 10 条，每条 `name` 等于文件名去掉 `.md`，`when` 非空。
  - `test_index_fits_budget`：`len(index_text().encode("utf-8")) <= 1500`，每份范式的名字和绝对路径都出现在索引里。
  - `test_local_override_wins`：在 `$TICKETD_HOME/paradigms/tdd.md` 写入 `when: 本机` 后，`load()` 里 `tdd` 的 `when == "本机"`、`path` 指向本机文件；本机新增的 `mine.md` 也出现在索引里。
  - `test_bad_frontmatter_is_skipped`：本机放一个没有 frontmatter 的文件，`load()` 不报错、也不包含它。
  - `test_prompt_text_appends_index`：`executors.prompt_text("claude")` 和 `prompt_text("codex")` 都以 `index_text()` 结尾。
- [ ] **Step 2: 运行确认失败** `/usr/bin/python3 -m unittest tests.test_paradigms -v`，预期 ImportError / AssertionError。
- [ ] **Step 3: 实现** `ticketd/paradigms.py` 和 10 份范式文档；`executors.prompt_text` 在末尾追加 `"\n\n" + paradigms.index_text()`。索引第一行固定为 `## 工作范式（索引；需要时用 Read 读正文，任务卡点名的先读）`，每条一行：`- <name>：<when>（<path>）`。
- [ ] **Step 4: 运行确认通过** 同上命令，以及 `tests.test_worker`、`tests.test_codex`。
- [ ] **Step 5: 提交** `feat(paradigms): ship paradigm library and index it in the worker prompt`

### Task 2: 任务卡按大类和关键词点名范式

**Files:**
- Modify: `ticketd/paradigms.py`（加 `pick`）、`ticketd/worker.py:11-21`（`ASSIGNMENT` 加 `{paradigms}`）、`ticketd/worker.py:123-131`（`compose_card`）
- Test: `tests/test_paradigms.py`、`tests/test_worker.py`

**Interfaces:**
- Consumes: Task 1 的 `load()`、`path_of()`。
- Produces: `paradigms.pick(cat: Optional[str], title: str, request: str) -> List[str]`（范式名，按下表顺序去重）；`paradigms.card_section(names: List[str]) -> str`（空列表返回 `""`）。

点名规则（`_RULES`，文本是标题加原话，统一 `unicodedata.normalize("NFKC")` 并转小写）：

| 条件 | 点名 |
|---|---|
| `cat == "code"` | change-grading、tdd、review、honest-delivery |
| 含 bug / 报错 / 修复 / 崩溃 / 不工作 / 修一下 | root-cause |
| 含 前端 / 页面 / 网页 / 组件 / 界面 / ui / react / vue / html / css | frontend-components |
| 含 小软件 / 小工具 / 网站 / 应用 / app / 系统 / 平台 / 后台 / 小程序 | fullstack-split |
| 含 github / 开源 / 公开 / 推送 / push / pr | privacy |
| 含 设计文档 / spec / 规格 / 改行为 | spec-first |

后五行只在 `cat == "code"` 时生效；其他大类返回 `[]`。

- [ ] **Step 1: 写失败的测试**
  - `test_pick_code_frontend_app`：`pick("code", "做个记账小工具", "要有网页界面")` 等于 `["change-grading","tdd","review","honest-delivery","frontend-components","fullstack-split"]`。
  - `test_pick_non_code_is_empty`：`pick("media", "海报", "做个网页风格的海报") == []`。
  - `test_pick_bug`：`"root-cause" in pick("code", "修 bug", "登录报错")`。
  - `test_card_lists_paradigm_paths`（test_worker）：`cat="code"`、原话「写个小网站」的新单，`compose_card(..., include_assignment=True)` 包含 `## 本单建议先读的工作范式`，以及 `fullstack-split.md` 的绝对路径；追问轮（`include_assignment=False`）不包含。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现** `pick`、`card_section`（标题 `## 本单建议先读的工作范式`，每条 `- <name>：<path>`）；`compose_card` 用 `ticket["cat"]` 调 `pick` 并填进 `{paradigms}`。
- [ ] **Step 4: 运行确认通过**：`tests.test_paradigms`、`tests.test_worker`。
- [ ] **Step 5: 提交** `feat(paradigms): name the paradigms to read on the assignment card`

### Task 3: 项目档案的格式、合并和撤回（纯函数）

**Files:**
- Create: `ticketd/projects.py`
- Test: `tests/test_projects.py`

**Interfaces:**
- Produces（Task 4~8 都依赖）：
  - `projects.parse(text: str) -> dict`：键有 `name`、`keywords: List[str]`、`dirs: List[str]`、`version: int`、`sections: "OrderedDict[str, List[str]]"`（小节标题到原始行）。
  - `projects.render(a: dict) -> str`：对规范格式满足 `render(parse(t)) == t`。
  - `projects.new_archive(name: str, keywords: List[str], dirs: List[str]) -> str`。
  - `projects.entries(a: dict, kind: str) -> List[dict]`：kind 是 `"D"` 或 `"X"`；每条含 `id`、`text`、`src`、`date`、`retired: Optional[str]`。
  - `projects.merge(text: str, *, tid: str, title: str, outcome: str, result_path: str, sections: dict, today: str) -> str`。
  - `projects.revert(text: str, tid: str) -> str`。
  - `projects.brief(text: str, archive_path: str) -> str`。
  - 常量：`BRIEF_MAX = 2048`、`STATUS_MAX_LINES = 40`、`HISTORY_KEEP = 5`、`TIDY_DECISIONS = 40`、`TIDY_BYTES = 32 * 1024`。

规范格式（`new_archive` 产出的就是这个，`render` 照它输出）：

```
# 项目档案：<名>
<!-- larkyard-project 1 -->
- 关键词：<a>、<b>
- 目录：<路径>、<路径>      （没有就写「无」）
- 版本：<n>

## 现状
<!-- 来源 <Txxxx> <YYYY-MM-DD> -->
<正文>

## 禁区
- X1 <内容>（<Txxxx> <YYYY-MM-DD>）
- X2 ~~<内容>~~（<Txxxx> <YYYY-MM-DD>；已被 <Tyyyy> 解除：<原因>）

## 已定的决定
- D1 <决定> —— <为什么>（<Txxxx> <YYYY-MM-DD>）

## 待办

## 相关工单
- <Txxxx> <标题>：<ready|failed|dropped>（<结果.md 路径>）

## 现状历史
<!-- 来源 <Txxxx> <YYYY-MM-DD> -->
<旧正文>
```

`merge` 的规则：
- 版本号加 1。决定和禁区按 `max(已有编号)+1` 追加，编号不复用。同一 `tid` 下文字相同的条目跳过，所以重复合并是幂等的。
- 推翻 / 解除：给对应条目加删除线，括号里追加 `；已被 <tid> 推翻：<原因>` 或 `；已被 <tid> 解除：<原因>`。
- 有现状时：把当前现状块整块移到「现状历史」最前面，历史只留 `HISTORY_KEEP` 版，再写入新现状。
- 「相关工单」里同一 `tid` 的行替换，没有就追加。
- `outcome != "ready"` 时只更新「相关工单」这一行。

`revert` 的规则：删掉 `src == tid` 的条目；撤掉由 `tid` 做的推翻 / 解除；当前现状的来源是 `tid` 时，恢复历史里最近一版来源不是 `tid` 的；删掉 `tid` 的相关工单行；版本号加 1。

`brief` 的输出：
- 第一行 `## 项目档案：<名>（背景，不是需求；和用户原话冲突时以原话为准）`，接着 `版本：<n>`。
- 内容按优先级排：有效禁区全部列出 > 现状 > 最近的有效决定（新的在前）。超过 `BRIEF_MAX` 时从低优先级开始截，截断处写 `…（全文见档案）`。
- 末尾固定写：档案全文路径；相关工单张数；三个小节的写法；`基于档案版本：<n>` 这条规则。

所有不认识的行（手写的自由文本）原样保留在所在小节；缺少的小节在 `render` 时按规范顺序补上空小节。

- [ ] **Step 1: 写失败的测试** `tests/test_projects.py`
  - `test_roundtrip_canonical`：`render(parse(new_archive("控制台", ["控制台","console"], []))) == new_archive(...)`。
  - `test_merge_appends_with_ids_and_bumps_version`：合并两条决定、一条禁区、一段现状后，`version == 2`；决定是 `D1`、`D2`，禁区是 `X1`，来源都是 tid；现状块带 `<!-- 来源 T0001 2026-11-29 -->`；相关工单里有 `T0001 测试：ready（/tmp/w/结果.md）`。
  - `test_merge_is_idempotent`：同一个 tid、同样的 sections 合并两次，条目数不变（版本号可以再加 1）。
  - `test_overturn_and_lift`：先合并出 D1、X1，再由 T0002 写 `overturn=[("D1","换方案")]`、`lift=[("X1","已迁移")]`；`entries(...,"D")[0]["retired"] == "已被 T0002 推翻：换方案"`；`brief` 里不再出现 D1 和 X1 的文字。
  - `test_status_history_keeps_five`：连续 7 次带现状的合并后，「现状历史」里正好 5 个来源块，最新的在前。
  - `test_revert_restores_previous_status_and_removes_entries`：T0001 合并后 T0002 再合并；`revert(text, "T0002")` 后，T0002 的条目和相关工单行都没了，现状来源回到 T0001，T0002 做的推翻也被撤掉。
  - `test_manual_free_text_survives_merge`（Review Focus 1）：在「已定的决定」里手写一行 `我手写的备注`，再删掉整个「待办」标题，合并后手写行还在原位置，「待办」在规范位置补回。
  - `test_brief_budget_and_priority`：塞 60 条决定、10 条禁区、40 行现状，`len(brief(...).encode()) <= 2048`，10 条禁区都在，以「…（全文见档案）」结尾的截断出现在决定部分。
  - `test_non_ready_only_updates_ticket_line`：`outcome="failed"` 时版本号加 1，但决定、禁区、现状都不变，只多一行相关工单。
- [ ] **Step 2: 运行确认失败** `/usr/bin/python3 -m unittest tests.test_projects -v`。
- [ ] **Step 3: 实现** `ticketd/projects.py`。按行解析：条目用 `^- (?P<id>[DX]\d+) (?P<body>.*)$` 识别，来源用 `（(?P<src>T\d{4,})\s(?P<date>\d{4}-\d{2}-\d{2})(?:；(?P<retired>.*))?）$` 识别。只依赖标准库。
- [ ] **Step 4: 运行确认通过**。
- [ ] **Step 5: 提交** `feat(projects): archive format with merge/revert/brief`

### Task 4: 结果.md 的三个小节和 worker 侧检查

**Files:**
- Modify: `ticketd/projects.py`（加 `parse_result`、`check_result`）、`ticketd/cli.py:612-630`（`main` 的 spool 分支）
- Test: `tests/test_projects.py`、`tests/test_cli.py`

**Interfaces:**
- Consumes: Task 3 的 `parse`、`entries`。
- Produces：
  - `projects.parse_result(text: str) -> dict`：键有 `decisions: List[Tuple[str,str]]`、`overturn: List[Tuple[str,str]]`、`bans: List[str]`、`lift: List[Tuple[str,str]]`、`status: Optional[str]`、`base_version: Optional[int]`、`missing: List[str]`。
  - `projects.check_result(result_path: Path, archive_path: Path) -> None`：不合格时抛 `core.TicketError`。

`结果.md` 里三个小节的写法（`prompts/worker.md` 里照抄这一段）：

```
## 本单决定
- <决定> —— <为什么>
- 推翻 D7：<原因>
- 无

## 禁区
- <新的禁区>
- 解除 X3：<原因>
- 无

## 项目现状
基于档案版本：<n>
<不超过 40 行，整段替换档案里的现状>
```

`check_result` 的报错文案（照抄）：
- 缺小节：`属于项目「<名>」的工单报 ready 前，结果.md 要有「本单决定」「禁区」「项目现状」三个小节（没有内容就写「- 无」）。缺：<小节名、小节名>。写法见 worker 提示里的「项目档案」。`
- 版本过期：`项目档案在你开工后已更新到版本 <n>（你基于版本 <m>）：重新读 <档案路径>，按新现状重写「项目现状」，第一行改成「基于档案版本：<n>」，然后再报 ready。`
- 现状超长：`「项目现状」超过 40 行，精简后再报。`
- 编号不存在：`「推翻 <id>」/「解除 <id>」的编号在档案里不存在：<id>。`

- [ ] **Step 1: 写失败的测试**
  - `test_parse_result_all_forms`：覆盖上面所有写法，「无」解析为空列表，`base_version == 3`。
  - `test_parse_result_missing_sections`：只有「本单决定」时，`missing == ["禁区", "项目现状"]`。
  - `test_check_result_messages`：四种不合格情况各一例，断言错误信息包含上面文案的关键片段（`缺：禁区`、`已更新到版本 4（你基于版本 3）`、`超过 40 行`、`编号在档案里不存在：D9`）。
  - `test_worker_side_ready_rejected_without_sections`（test_cli）：设置 `TICKETD_SPOOL=<workdir>/.reports`、`TICKETD_PROJECT_ARCHIVE=<archive>`，结果.md 缺小节时，`cli.main(["report","--status","ready","--summary","好了"])` 返回 2，`.reports/` 里没有新文件；补齐后返回 0。`--status blocked` 不检查。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现** `parse_result`、`check_result`；`cli.main` 的 spool 分支在 `status == "ready"` 且环境变量 `TICKETD_PROJECT_ARCHIVE` 非空时调用 `check_result(Path(workdir)/"结果.md", Path(archive))`。档案读不了时不拦（打印一行提示后照常写 spool）。
- [ ] **Step 4: 运行确认通过**：`tests.test_projects`、`tests.test_cli`。
- [ ] **Step 5: 提交** `feat(projects): result sections and worker-side ready check`

### Task 5: 项目登记、匹配和 `ticket project` / `ticket new --project`

**Files:**
- Modify: `ticketd/config.py`（加 `projects_dir()`：`TICKETD_PROJECTS`，默认 `workroot() / "项目"`）、`config.example.env`、`README.md` 配置表
- Modify: `ticketd/db.py:90-118`（`MIGRATIONS` 加 `("tickets", "project", "TEXT")`）
- Modify: `ticketd/projects.py`（登记、匹配、文件读写）、`ticketd/core.py:117-156`（`create_ticket` 加 `project: Optional[str] = None`）、`ticketd/cli.py`（`new --project`、`project` 子命令、`cmd_new` 的回复）
- Test: `tests/test_projects.py`、`tests/test_cli.py`、`tests/test_db.py`

**Interfaces:**
- Consumes: Task 3 的 `new_archive`、`parse`。
- Produces：
  - `projects.NAME_RE = re.compile(r"^[^\s/\\.][^/\\]{0,39}$")`。
  - `projects.archive_path(name: str) -> Path`（`projects_dir()/name/"档案.md"`）。
  - `projects.all_projects() -> List[dict]`（名字、关键词、目录、版本、路径；解析不了的跳过）。
  - `projects.create(name: str, keywords: List[str], dirs: List[str]) -> Path`。
  - `projects.write_archive(con, name: str, fn: Callable[[str], str]) -> str`：在 `db.tx(con)` 里读出、改写、原子替换（写临时文件再 `os.replace`），返回新文本。之后所有改档案的地方都走它，这样守护进程和 CLI 之间是串行的。
  - `projects.resolve(arg: Optional[str], title: str, request: str, note: Optional[str], grants: List[str]) -> Tuple[Optional[str], List[str]]`：返回（归入的项目，平局时的候选）。
  - `core.create_ticket(..., project: Optional[str] = None)`：把名字写进 `tickets.project`。

匹配规则：
- 文本是标题、原话、备注拼起来，做 NFKC 并转小写。每个项目的得分 = 命中的关键词个数 + 10 × 落在项目目录里的 `--grant` 个数。
- 最高分唯一且 > 0 时归入；最高分有多个时不归入，返回候选。
- `arg == "none"` 时不归入；`arg` 是项目名时，项目必须存在，否则报 `没有项目「X」：先 ticket project new X --keyword …`。

`create` 的校验：名字要匹配 `NAME_RE`；至少一个关键词，每个关键词去掉空白后 ≥ 2 个字符（Review Focus 3）；目录要是存在的绝对路径；项目已存在就报错。

CLI：
- `ticket new ... [--project <名|none>]`。
- `ticket project new <名> --keyword K [--keyword K2 ...] [--dir D ...]`。
- `ticket project ls`：每行 `<名> 版本 <n> 关键词 <…>`。
- `ticket project show <名>`：打印档案全文。
- `ticket project import <名> <文件> [--replace]`：先 `parse` 校验，名字必须和标题里的一致。

`cmd_new` 的回复在原有 ack 后面追加一行：
- 归入时：`归入项目：<名>（不对就说「不是这个项目」或「归到 <别的项目>」）`。
- 平局时：`可能属于项目 <A> / <B>，没有归入（要归入就说「归到 <名>」）`。
- 没有命中：不加。

- [ ] **Step 1: 写失败的测试**
  - `test_project_dir_default_and_override`：默认是 `$TICKETD_WORKROOT/项目`；设了 `TICKETD_PROJECTS` 就用它。
  - `test_create_rejects_bad_names_and_short_keywords`（Review Focus 3、4）：`"../x"`、`"a/b"`、`".h"`、`""` 都抛 `TicketError`；关键词 `["工"]` 抛错。
  - `test_resolve_unique_tie_none_and_explicit`：唯一命中返回 `("控制台", [])`；两个项目同分返回 `(None, ["A","B"])`；`"none"` 返回 `(None, [])`；不存在的显式名抛错。
  - `test_resolve_grant_under_project_dir_wins`：关键词没命中，但 `--grant` 落在项目目录里时归入。
  - `test_new_ticket_records_project_and_ack_line`（test_cli）：`cli.main(["new", ...])` 的标准输出包含 `归入项目：控制台`，`tickets.project == "控制台"`。
  - `test_migration_adds_project_column`（test_db）：老库连接后有 `project` 列。
  - `test_project_cli_roundtrip`：`project new` → `project ls` 能看到 → `project show` 输出等于档案文件 → `project import` 不带 `--replace` 覆盖已有项目时报错。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现** 上面的接口和 CLI；`config.example.env`、README 配置表加 `TICKETD_PROJECTS`。顺手确认没有代码在遍历 `workroot()` 下的所有目录（目前只有 `core._norm_grant` 和 `create_ticket` 用到），所以「项目」目录不会被当成工单。
- [ ] **Step 4: 运行确认通过**：`tests.test_projects`、`tests.test_cli`、`tests.test_db`、`tests.test_config`。
- [ ] **Step 5: 提交** `feat(projects): register, match and attach tickets to projects`

### Task 6: 开工时披露、收尾时自动合并

**Files:**
- Modify: `ticketd/worker.py`（`ASSIGNMENT` 加 `{project}`；`compose_card`；`worker_env` 设置 `TICKETD_PROJECT_ARCHIVE`；`COMPACT_PROMPT` 加一句）
- Modify: `ticketd/core.py:336-374`（`add_report` 在事务之后调 `projects.on_final_report`）
- Modify: `ticketd/projects.py`（加 `on_final_report`）
- Modify: `prompts/worker.md`（新增「## 项目档案」一节；「追问与恢复」里的「以工单目录和结果.md为准」改成「以工单目录、结果.md 和项目档案为准」）
- Test: `tests/test_worker.py`、`tests/test_projects.py`、`tests/test_scheduler.py`

**Interfaces:**
- Consumes: Task 3 的 `brief`、`merge`；Task 4 的 `parse_result`；Task 5 的 `archive_path`、`write_archive`、`tickets.project`。
- Produces: `projects.on_final_report(con, ticket_id: str, status: str) -> None`（不抛异常）；事件种类 `project_merge`、`project_sections_missing`、`project_merge_failed`（经 `metrics.record`）。

细则：
- 任务卡只在第一轮（`include_assignment=True`）放 `projects.brief(...)`。档案不存在或读不了时这一节不放，并记 `project_merge_failed`。
- `worker_env`：工单有项目时设置 `env["TICKETD_PROJECT_ARCHIVE"] = str(archive_path(name))`。
- `COMPACT_PROMPT` 在「工单号和工单目录」后面加：`所属项目和项目档案路径、结果.md 里已写下的本单决定 / 禁区 / 项目现状`。
- `on_final_report` 只在 `status in ("ready","failed","dropped")` 且工单有项目时执行。用 `safefs.open_read_under(workdir, "结果.md")` 读，最多 256KB，不跟随链接（Review Focus 2）。
  - `ready` 时小节不全：记 `project_sections_missing`，并照 `outcome="ready"` 合并能解析出来的部分（至少更新相关工单行）。
  - 一切异常都吞掉并记 `project_merge_failed`，不能让 `add_report` 失败。
- `prompts/worker.md` 的「## 项目档案」写这几件事：
  - 任务卡里有档案摘要时，先读档案全文里和本单相关的部分；
  - 报 ready 前写好 Task 4 定的三个小节；
  - 「基于档案版本」这条规则；
  - 用户说「不是这个项目 / 归到 X」时执行 `ticket project set <X|none>`（Task 7），然后报 ready 或接着做。

- [ ] **Step 1: 写失败的测试**
  - `test_card_includes_project_brief_first_round_only`：有项目的单，第一轮任务卡包含 `## 项目档案：控制台（背景，不是需求`，追问轮不包含。
  - `test_card_project_section_codex`（Review Focus 5）：`executor="codex"` 的单，第一轮同样包含这一节；`worker_env` 有 `TICKETD_PROJECT_ARCHIVE`。
  - `test_compact_prompt_mentions_project`：`"项目档案路径" in worker.COMPACT_PROMPT`。
  - `test_ready_report_merges_into_archive`（test_scheduler，走 fake claude 的 `[[fake:ready]]`）：先写好包含三个小节的 `结果.md`，单跑完后档案版本加 1，有 `D1`，有相关工单行，`events` 里有 `project_merge`。
  - `test_ready_without_sections_records_missing`：`结果.md` 缺小节、直接用 `core.add_report` 报 ready（模拟绕过 worker 侧检查）时，`events` 有 `project_sections_missing`，档案里多了相关工单行。
  - `test_result_md_symlink_or_huge_is_safe`（Review Focus 2）：`结果.md` 是指向工单目录外文件的符号链接，或者大小是 300KB 时，`add_report` 不抛异常，档案里不出现外部文件的内容，并记 `project_sections_missing` 或 `project_merge_failed`。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现** 上面的细则。
- [ ] **Step 4: 运行确认通过**：`tests.test_worker`、`tests.test_projects`、`tests.test_scheduler`、`tests.test_codex`、`tests.test_core`。
- [ ] **Step 5: 提交** `feat(projects): brief on the assignment card, merge on final report`

### Task 7: 改归属（主会话和 worker 两个入口，可撤回）

**Files:**
- Modify: `ticketd/projects.py`（加 `reassign`）、`ticketd/core.py:242-334`（`write_spool` 旁边加 `write_spool_project`；`_check_spool_schema` 和 `ingest_spool` 认识 `kind == "project_set"`）、`ticketd/cli.py`（`project set`；`main` 的 spool 分支）
- Test: `tests/test_projects.py`、`tests/test_cli.py`、`tests/test_core.py`

**Interfaces:**
- Consumes: Task 3 的 `revert`、`merge`；Task 5 的 `write_archive`、`tickets.project`；Task 6 的 `on_final_report` 里读结果.md 的那段（抽成 `projects._read_result(workdir) -> Optional[str]` 共用）。
- Produces: `projects.reassign(con, ticket_id: str, name: Optional[str]) -> str`（返回给用户看的一句话）；`core.write_spool_project(spool_dir: str, name: str) -> Path`；spool 文件格式 `{"kind": "project_set", "project": "<名|none>"}`。

细则：
- `reassign` 的步骤：
  1. 有旧项目时，对旧档案执行 `revert(text, tid)`；
  2. 更新 `tickets.project`；
  3. 有新项目、且这张单已经报过 ready 时，用它的结果.md 合并进新档案；
  4. 记 `project_set` 事件，detail 写 `旧 → 新`。
- 返回文案：
  - 改到别的项目：`已把 <tid> 从「<旧|无>」改到「<新>」`；
  - 改成不属于项目：`已把 <tid> 移出项目「<旧>」`。
- CLI：`ticket project set <名|none> [--ticket T]`。`--ticket` 默认取 `TICKETD_TICKET`。
  - 沙箱里（有 `TICKETD_SPOOL`）只写 spool，打印 `已登记改归属，ticketd 收件后生效`；
  - 沙箱外直接调 `reassign`。
- spool 里的 `project` 字段最多 40 个字符，并且要满足 `NAME_RE` 或等于 `"none"`；不合格就按现有逻辑改名成 `.bad`。

- [ ] **Step 1: 写失败的测试**
  - `test_reassign_reverts_old_and_merges_new`：工单已经 ready 并合并进 A 之后，`reassign(con, tid, "B")`：A 里没有它的条目和相关工单行，B 里有；返回文案匹配。
  - `test_reassign_to_none`：移出后 `tickets.project IS NULL`，A 被撤回。
  - `test_worker_spool_project_set`（test_core）：`write_spool_project(spool, "B")` 之后执行 `ingest_spool`，效果同上；`project` 写成 `"../x"` 的 spool 文件变成 `.bad`，归属不变。
  - `test_cli_project_set_in_sandbox_writes_spool`（test_cli）：设置 `TICKETD_SPOOL` 后执行 `cli.main(["project","set","B"])`，返回 0，`.reports/` 里多一个 `kind=project_set` 的文件，数据库没有被打开（沿用 test_cli 里现有的「沙箱内不开库」测法）。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现**。
- [ ] **Step 4: 运行确认通过**：`tests.test_projects`、`tests.test_core`、`tests.test_cli`。
- [ ] **Step 5: 提交** `feat(projects): reassign a ticket from the main session or the worker`

### Task 8: 主会话约定、统计、文档

**Files:**
- Modify: `workspace/CLAUDE.md.tmpl`（新增「长期项目」一段）、`workspace/CLAUDE.md.history`（追加改之前的模板摘要）
- Modify: `ticketd/metrics.py`（`stats` 加两行）
- Modify: `docs/spec.md`（新增 §15，并在 §5.1、§5.3、§7.3 写「调整」）、`CHANGELOG.md`
- Test: `tests/test_workspace.py`（现有测试会查模板摘要）、`tests/test_metrics.py`

**Interfaces:**
- Consumes: Task 5 的 `all_projects`、CLI 命令名；Task 6 的事件种类。

主会话约定（照这个意思写，放在「派单」之后）：
- 用户同一主题第二次派单、或者明显在推进一件持续的事时，回复里**提议**建项目，给出名字和 2～5 个关键词；用户回「建」才执行 `ticket project new …`。
- 派单时能确定项目就加 `--project <名>`；拿不准就不加，由 ticketd 匹配。
- `ticket new` 输出里的「归入项目」行原样转给用户。
- 用户说「不是这个项目 / 归到 X」（没有引用工单卡片时会到这里）→ 执行 `ticket project set <X|none> --ticket <工单号>`。
- 给已有的长期项目建档：派一张单，让 worker 读相关工单的结果.md，按 `ticket project show` 展示的格式写一份档案草稿，并把草稿发给用户；用户确认后执行 `ticket project import <名> <草稿路径>`。

`stats` 新增两行（没有项目时不显示第一行，窗口里没有写代码单时不显示第二行）：
- `项目档案：<N> 个项目；本期合并 <M> 次，<K> 次缺小节<；档案该整理了：<名>（有效决定 <n> 条）>`。整理提示的条件：有效决定超过 `TIDY_DECISIONS`，或档案超过 `TIDY_BYTES`。
- `写代码单：<n> 张，平均每张 $<x>`，取窗口内新建、`cat='code'` 的工单的 `cost_usd`。

- [ ] **Step 1: 写失败的测试**
  - `test_stats_project_line`：建 2 个项目，制造 3 个 `project_merge` 事件和 1 个 `project_sections_missing` 事件；输出包含 `项目档案：2 个项目；本期合并 3 次，1 次缺小节`；其中一个档案塞入 41 条有效决定后，输出包含 `档案该整理了`。
  - `test_stats_code_cost_line`：两张 code 单，成本分别是 1.0 和 3.0，输出包含 `写代码单：2 张，平均每张 $2.00`。
  - 模板相关的现有测试（`test_every_committed_template_is_known` 等）在追加 history 摘要后通过。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现**。改模板之前，先用 `workspace.py` 里同样的摘要算法算出当前模板的摘要，追加到 `CLAUDE.md.history`，格式照现有行：`<sha256> # <短提交号> <日期>`。spec §15 写清三层结构、各项上限、命令、事件和可撤回规则；§5.1、§5.3、§7.3 各写一条「调整（2026-11-29）」。CHANGELOG「## 未发布」加一条面向用户的说明。
- [ ] **Step 4: 全量验证**：`/usr/bin/python3 -m unittest discover -s tests`（除了 6 个进程用例的环境限制外，全部通过）；`/usr/bin/python3 scripts/check_private.py` 通过。
- [ ] **Step 5: 提交** `feat(projects): main-session rules, stats lines, spec §15`
- [ ] **Step 6: 真实链路自检（要花几美分，执行前先问用户）** `/usr/bin/python3 scripts/selftest.py`：任务卡变了，确认真实 claude 仍然照常收尾。
