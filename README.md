# OpenHaven

OpenHaven 是一个求职助手。你可以在网页上浏览飞书岗位、按岗位要求优化简历、查看检查报告，并在支持的招聘网站上自动投递。命令行也提供求职材料生成、岗位查询和单岗位投递功能。

网页操作见[生成和预览简历](#生成和预览简历)、[网页自动投递](#网页自动投递)和[网站支持与附件格式](#网站支持与附件格式)。使用命令行投递时，请参阅[命令行单岗位投递](#命令行单岗位投递)。

材料生成支持六类工作流，提供技术赛道与体制赛道两套提示词。系统按来源 ID 引用候选人素材，校验字数、数字、敏感资历词、素材引用和禁用动作，并保存同一招聘场次的上下文快照和投递台账。

## 快速开始

要求 Python 3.11 或更高版本。

前端使用 Vue 3 和 Element Plus，要求 Node.js 18 或更高版本。生成简历 PDF、检查版式和自动投递需要本机安装 Google Chrome。先启动本地 API。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[apply]'
PYTHONPATH=src .venv/bin/python -m openhaven serve
```

再启动前端：

```bash
cd frontend
npm install
npm run dev
```

打开 Vite 显示的本地地址，点击首页的“查看岗位”进入 `/jobs/`。列表默认显示完全未投递的记录。“已投递”筛选包含部分已投递和全部已投递的记录。

在项目根目录运行后端测试。

```bash
.venv/bin/python -m unittest discover -s tests -v
```

查看智能体将发送给模型的请求包（不会联网）：

```bash
PYTHONPATH=src .venv/bin/python -m openhaven \
  --profile data/candidate_profile.example.json \
  --request examples/jd_analysis.json \
  --dry-run
```

接入兼容 Chat Completions 的模型服务：

```bash
export OPENHAVEN_API_KEY='your-key'
PYTHONPATH=src .venv/bin/python -m openhaven \
  --profile data/candidate_profile.example.json \
  --request examples/jd_analysis.json \
  --endpoint https://your-provider.example/v1/chat/completions \
  --model your-model
```

上述材料生成命令只读取本地 JSON、请求指定的大模型接口并输出文本结果。

## 飞书岗位与简历投递

默认读取 `.env` 中 `OPENHAVEN_LARK_BASE_URL` 指定的“📁2027校招汇总表 / 央国企🏨”视图；也可通过 `--base-url` 覆盖：

```bash
PYTHONPATH=src .venv/bin/python -m openhaven jobs --limit 10
PYTHONPATH=src .venv/bin/python -m openhaven jobs --keyword 中建投信托
PYTHONPATH=src .venv/bin/python -m openhaven jobs --role 工程师 --major 计算机
```

### 生成和预览简历

1. 登录 `lark-cli`。在“设置 → 用户基本信息”保存联系方式和教育经历，上传基本简历（TXT、MD、DOCX 或可提取文字的 PDF，最大 4 MB），并配置“解析模型”。
2. 在 `/jobs/` 选择招聘记录，核对目标岗位和岗位描述，点击“生成优化简历”。系统根据基本简历筛选经历，最多保留 3 条核心技能和 3 段项目或实习。每个项目都要有项目描述、个人职责和项目业绩。
3. 查看“简历检查”报告。点击“预览效果”会重新读取该招聘记录和目标岗位的最新保存版本。没有保存版本时显示模板示例。生成后可下载 `姓名-岗位名称.pdf` 或 `姓名-岗位名称.docx`。

### 网页自动投递

在岗位详情点击“开始自动投递”即可发起任务，手动生成简历是可选步骤。系统优先解析招聘公告，必要时读取投递页面。实际投递需要有效的 HTTPS 投递链接。岗位详情显示解析结果和任务进度。

确认具体岗位后，系统会按当前岗位要求复查最新保存的简历。合格版本可直接复用，缺少版本时从基本简历生成。自动投递前须通过以下五项检查。

- **页数**　实际 PDF 为一页。
- **版式与信息**　核对 A4 纵向版式、联系方式、项目完整性和导出正文。
- **正文与留白**　检查正文内容量。页尾留白最多占可用高度的 20%，页首或正文之间的连续空白最多占 12%。
- **岗位匹配**　先从岗位描述独立提取核对清单，再逐条查找简历原文证据。漏项或缺少证据时无法通过。
- **错别字**　核对正文中的疑似错字及修改建议。

手动生成时，连续三次未获得有效修改会在报告中列出剩余问题。自动投递任务会针对未通过的项目返修并复查。连续三轮局部返修没有改善时，系统会从基本简历重新筛选证据并重写，随后继续检查。原始资料缺少必要资质时，返修可能持续进行，可在“投递过程”取消任务。缺少联系方式、无法取得岗位要求或检查服务持续不可用时，页面会提示原因。

### 网站支持与附件格式

- **Hotjob** 支持上传弹窗和在线简历编辑页。导入新简历可能覆盖网站上的现有简历。系统确认保存后，会核对投递请求中的岗位 ID 和简历 ID。
- **云南省第一人民医院** 报名流程会查找简历专用上传字段，在保存报名表和提交审核前核对岗位及附件。
- **配置站点** 系统会在上传前和提交前复核所选岗位。原生文件输入框会核对文件名和文件内容。异步上传会核对文件名及附件 ID、下载地址或内容摘要。若网站只显示文件名，系统会停止提交。详见[站点配置](site_configs/README.md)。
- **其他 HTTPS 站点** 可尝试识别岗位和报名入口。无法确认网站使用已核验简历时，任务会在提交前停止。

如果报名表缺少岗位要求，可以先在岗位详情填写完整描述并生成优化简历。医院和配置站点的投递流程可读取该岗位已保存的描述。

网页投递优先上传已检查的 PDF。网站仅接受其他格式时，系统会按网站声明尝试 DOCX、DOC、RTF 或 TXT。上传 DOCX、DOC 或 RTF 需要 LibreOffice 复核页数和版式，请确保 `libreoffice` 或 `soffice` 命令可用。TXT 会核对导出文本。格式不支持或转换后核验失败时，任务会停止并提示原因。

遇到登录、验证码、报名承诺书或需手动补充的材料时，按“投递过程”中的提示操作。未确认提交成功时，先在招聘网站核实结果，再决定是否继续。

### 模型与跟踪

从工作台侧栏的“设置”进入 `/settings/`，统一填写解析模型的 HTTPS 接口、模型名和 API Key。网页端的公告解析、岗位匹配、简历优化和检查共用此配置。设置保存在本机 `.openhaven/model-settings.json`，服务重启后仍有效；密钥不会回传到页面，也不会写入数据库或浏览器存储。请限制对服务器上该文件的访问。首次配置也可在启动前设置 `HEYROUTE_API_KEY`，或填入项目根目录的 `.env`。接口默认 `https://heyroute.net/v1/chat/completions`，模型默认 `gpt-6.1-sol`；可用 `OPENHAVEN_LLM_ENDPOINT` 和 `OPENHAVEN_LLM_MODEL` 覆盖。未配置密钥时仍可读取正文，但投递流程会显示“未解析”。

要在 Langfuse 查看投递流程解析的模型输入、原始回复、耗时和错误，安装 `.venv/bin/python -m pip install -e '.[observability]'`，并在 `.env` 配置 `LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY` 和对应区域的 `LANGFUSE_BASE_URL`（见 [Langfuse 配置文档](https://langfuse.com/docs/observability/get-started)）。可设置 `LANGFUSE_TRACING_ENVIRONMENT=development` 区分测试跟踪。重启 API 后，新的投递流程解析会显示为 `parse-application-flow` 跟踪；`read-application-page` 或 `read-wechat-article` 显示读取步骤，`ocr-article-images` 显示图片文字识别结果，`extract-application-steps` 显示模型消息、原始回复和接口返回的 token 用量，`task_id` 可与 API 任务对应。Langfuse 凭据只在服务端读取；开启后，发送给模型的页面正文及识别出的图片文字也会进入 Langfuse。命令行材料生成中的候选人资料不会写入该跟踪。未配置两项密钥时不启用跟踪。

简历优化、岗位要求提取、检查、局部返修和整版重写分别使用 `optimize-resume`、`extract-resume-requirements`、`check-resume`、`repair-resume` 和 `rebuild-resume`。这些调用会把相应资料发送给配置的模型服务。Langfuse 记录模型调用和接口返回的用量，省略简历提示词与模型回复正文。自动投递调用可按 `task_id` 关联。

### 数据保存与任务恢复

基本简历原文件加密保存在本机 `.openhaven/resumes/`。优化简历按用户、招聘记录和目标岗位分版本加密保存，包含岗位描述、简历内容、检查报告和生成的文件。默认使用 `.openhaven/state.json`，启用 PostgreSQL 后使用 `optimized_resumes` 表。

操作期间请保持服务和招聘网站浏览器窗口开启。服务重启后，未完成的任务会等待用户核对招聘网站。已提交则标记为已投递，未提交则点击继续。浏览器中尚未提交的表单和上传文件可能需要重新填写。

如需将投递台账存入 Neon PostgreSQL，在项目根目录复制 `.env.example` 为 `.env`，从 Neon 项目的 **Connect** 页面分别填入连接池地址 `DATABASE_URL` 和直连地址 `DATABASE_URL_UNPOOLED`，然后安装依赖并启动 API：

```bash
.venv/bin/python -m pip install -e '.[apply,db]'
PYTHONPATH=src .venv/bin/python -m openhaven serve
```

后端启动时使用直连地址创建 `openhaven_state`、`async_tasks`、`optimized_resumes` 等表，并迁入旧任务表中的记录，运行时使用连接池地址读写台账和任务状态。连接角色需要有建表权限。`.env` 已加入 Git 忽略规则，不要把连接字符串写入前端代码。

`async_tasks` 以 `task_id` 为主键，用 `task_type` 区分 `application` 和 `article_read`；通用列保存 `status`、`created_at`、`updated_at`、`finished_at`，各任务原有字段保存在 `data` JSONB 中。旧任务表保留作为迁移来源，新任务统一写入 `async_tasks`。

用户基本信息包含姓名、联系方式、邮箱、身份证号、性别、出生年月、民族、籍贯、政治面貌、最高学历学位、本硕博学校与专业及代码、最高学历起止时间；意向培养方向不保存。资料按当前本机系统账号关联到 `openhaven_users.id`，PostgreSQL 的 `candidate_info.user_id` 为主键及外键；服务端自动识别账号，不接受浏览器传入用户 ID。所有资料用 Fernet 加密后写入 `candidate_info.encrypted_data`；未配置 PostgreSQL 时保存在本地 `.openhaven/state.json` 的按用户加密字段。启动时自动将原单用户记录归属当前系统账号，并移除旧明文列。密钥保存在 `.openhaven/profile.key`，稳定用户 ID 保存在 `.openhaven/local-user-<UID>.id`（均为 0600）；请一并备份。多实例部署时可通过 `OPENHAVEN_PROFILE_KEY` 指定同一密钥，并保留相同用户 ID 文件。本机服务仍按单个运行服务的系统账号识别用户，不提供浏览器账号登录。

### 命令行单岗位投递

按实际表单修改 [examples/job_site.example.json](examples/job_site.example.json) 的域名和选择器。命令行投递默认读取已保存的用户基本信息。`--contact` 可用 JSON 文件覆盖其中的字段，例如 `{"name":"张三"}`。

```bash
PYTHONPATH=src .venv/bin/python -m openhaven apply \
  --record-id recxxxxxxxx \
  --role '工程师' \
  --site-config /absolute/path/site.json
```

`apply` 只处理指定记录和岗位。网站要求上传简历时，命令行会等待用户在浏览器手动上传并按回车，然后点击配置的投递按钮；只有检测到配置的成功提示，才把记录写为“已投递”。招聘网站各自的登录、岗位选择和表单结构不同，必须为目标站点配置并验证选择器；验证码或额外步骤需要人工处理。未检测到成功提示时返回 `unverified`，不会自动重试或记录为已投递。
需要先登录的网站可加 `--pause-for-login`，在浏览器完成登录并进入投递页后按回车继续。

## 请求格式

```json
{
  "workflow": "jd_analysis",
  "style": "technical",
  "application_id": "company-role-2027",
  "payload": {
    "jd_text": "粘贴岗位描述"
  }
}
```

支持的 `workflow`：

- `jd_analysis`
- `form_answers`
- `resume_rewrite`
- `interview_kit`
- `application_ledger`
- `cover_letter`

完整设计、边界与生产化建议见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。
