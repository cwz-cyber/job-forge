# OpenHaven

OpenHaven 是一个面向求职者的材料加工智能体原型。材料生成工作流仍由用户人工核对；另提供独立的飞书岗位读取和单岗位简历投递命令。

这个仓库目前包含：

- Vue 3 + Element Plus 前端岗位投递页；
- 六类求职工作流的统一编排层；
- 带来源 ID 的候选人素材库；
- 技术赛道与体制赛道两套提示词；
- 字数、数字、敏感资历词、素材引用和禁用动作校验；
- 同一招聘场次的上下文快照和投递台账；
- 无第三方依赖的 OpenAI-compatible 模型适配器；
- 可离线运行的测试与 dry-run 模式。
- 飞书多维表格岗位读取、云南省第一人民医院报名流程续跑与基于站点配置的单岗位投递。

## 快速开始

要求 Python 3.11 或更高版本。

前端使用 Vue 3 和 Element Plus，要求 Node.js 18 或更高版本。自动投递还需要 Google Chrome。先启动本地 API：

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

打开 Vite 显示的本地地址，点击首页的“查看岗位”进入 `/jobs/` 子页。岗位搜索和简历投递只在这个子页显示。列表显示投递状态，默认只显示完全未投递的记录；“已投递”筛选包含部分已投递和全部已投递，可切换查看全部。云南省第一人民医院已内置报名流程；其他 HTTPS 岗位链接会走通用识别流程。复杂网站可在 [site_configs](site_configs/README.md) 配置精确选择器。生成功能仍通过下方命令行运行。

```bash
python3 -m unittest discover -s tests -v
```

查看智能体将发送给模型的请求包（不会联网）：

```bash
PYTHONPATH=src python3 -m openhaven \
  --profile data/candidate_profile.example.json \
  --request examples/jd_analysis.json \
  --dry-run
```

接入兼容 Chat Completions 的模型服务：

```bash
export OPENHAVEN_API_KEY='your-key'
PYTHONPATH=src python3 -m openhaven \
  --profile data/candidate_profile.example.json \
  --request examples/jd_analysis.json \
  --endpoint https://your-provider.example/v1/chat/completions \
  --model your-model
```

上述材料生成命令只读取本地 JSON、请求指定的大模型接口并输出文本结果。

## 飞书岗位与简历投递

默认读取当前项目使用的“📁2027校招汇总表 / 央国企🏨”视图：

```bash
PYTHONPATH=src python3 -m openhaven jobs --limit 10
PYTHONPATH=src python3 -m openhaven jobs --keyword 中建投信托
PYTHONPATH=src python3 -m openhaven jobs --role 工程师 --major 计算机
```

投递需要已登录的 `lark-cli` 和本地简历；浏览器依赖按上面的启动步骤安装。

先在“设置 → 用户基本信息”保存身份、联系方式和教育经历等资料（不含意向培养方向）。网页中选择“云南省第一人民医院—博士专业技术岗位”后即可启动投递，服务会从服务端读取已保存的信息，然后打开招聘网站。遇到注册、验证码登录、简历上传或报名表必填材料时，页面显示“待用户操作”。在打开的浏览器完成操作后，回到网页点击“我已完成，继续自动投递”。服务会继续选择单位和岗位、保存报名表并提交审核。

其他有 HTTPS 投递链接或公告链接的岗位可从同一页面发起。通用流程会尝试进入指定岗位、填写姓名/邮箱/电话并提交；网站要求上传简历时会暂停，由用户在浏览器手动上传后继续。页面结构不明确、需要登录或验证码、缺少其他必填材料时也会暂停待用户操作。未看到明确的成功提示时会标为“待核实”，不会记录为“已投递”。没有可用 HTTPS 链接的岗位仍需按公告人工投递。完成投递后，可在岗位详情选择具体岗位并手动标记为“已投递”；状态保存在现有台账中。

未配置站点的 HTTPS 投递页面会按可见字段标签尝试填写已保存的基本信息和教育经历；可识别的出生年月和省市选择器也会尝试填写。意向培养方向不保存到用户资料，若网站要求填写，请在浏览器中手动选择。无法可靠匹配的字段和文件上传留给用户在浏览器处理。

在 `/jobs/` 选择岗位后，从详情点击“解析投递流程”会优先读取该岗位的“投递链接”；没有可读取的 HTTPS 投递链接时才使用“公告链接”。普通招聘网站和公众号页面都先尝试 WebFetch；普通网站的内容若由 JavaScript 生成，会再用无界面 Chrome 读取；仍无法取得内容时打开本机 Chrome。需要登录或验证时，在浏览器完成后点击“我已完成，继续读取”。若投递链接是二维码页面，结果会在顶部显示二维码；需要微信扫码授权的后续页面无法直接读取，详情会明确提示当前只有入口内容。读取和解析在后台执行，任务状态及投递流程、原文依据、页面正文、链接和图片直接显示在岗位详情页。公众号静态图片在 macOS 上优先用系统 Vision 识别文字（需要 `swift` 命令），其他环境使用已配置且支持图片输入的模型；识别结果显示在详情页并用于提取步骤。GIF 和非微信图片仍需人工查看，识别文字也应核对原图。页面读取状态在 PostgreSQL 中保存于 `async_tasks` 表，服务重启后未完成的浏览器任务需重新发起。

从工作台侧栏的“设置”进入 `/settings/`，统一填写解析模型的 HTTPS 接口、模型名和 API Key。后续公众号文章解析任务共用此配置。设置保存在本机 `.openhaven/model-settings.json`，服务重启后仍有效；密钥不会回传到页面，也不会写入数据库或浏览器存储。请限制对服务器上该文件的访问。首次配置也可在启动前设置 `HEYROUTE_API_KEY`，或填入项目根目录的 `.env`。接口默认 `https://heyroute.net/v1/chat/completions`，模型默认 `gpt-6.1-sol`；可用 `OPENHAVEN_LLM_ENDPOINT` 和 `OPENHAVEN_LLM_MODEL` 覆盖。未配置密钥时仍可读取正文，但投递流程会显示“未解析”。

要在 Langfuse 查看模型输入、原始回复、耗时和错误，安装 `.venv/bin/python -m pip install -e '.[observability]'`，并在 `.env` 配置 `LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY` 和对应区域的 `LANGFUSE_BASE_URL`（见 [Langfuse 配置文档](https://langfuse.com/docs/observability/get-started)）。可设置 `LANGFUSE_TRACING_ENVIRONMENT=development` 区分测试跟踪。重启 API 后，新的投递流程解析会显示为 `parse-application-flow` 跟踪；`read-application-page` 或 `read-wechat-article` 显示读取步骤，`ocr-article-images` 显示图片文字识别结果，`extract-application-steps` 显示模型消息、原始回复和接口返回的 token 用量，`task_id` 可与 API 任务对应。Langfuse 凭据只在服务端读取；开启后，发送给模型的页面正文及识别出的图片文字也会进入 Langfuse。命令行材料生成中的候选人资料不会写入该跟踪。未配置两项密钥时不启用跟踪。

操作期间请保持服务和招聘网站浏览器窗口开启。配置 PostgreSQL 后，任务状态和恢复所需的岗位资料会写入 `async_tasks` 表，本次填写的信息加密保存。服务重启后，未完成的任务会等待用户核对招聘网站：已提交则标记为已投递，未提交则点击继续，系统从安全步骤重新打开网站投递；浏览器中尚未提交的表单和上传文件可能需要重新填写。只有网站显示已提交状态，台账才记为“已投递”。

如需将投递台账存入 Neon PostgreSQL，在项目根目录复制 `.env.example` 为 `.env`，从 Neon 项目的 **Connect** 页面分别填入连接池地址 `DATABASE_URL` 和直连地址 `DATABASE_URL_UNPOOLED`，然后安装依赖并启动 API：

```bash
.venv/bin/python -m pip install -e '.[apply,db]'
PYTHONPATH=src .venv/bin/python -m openhaven serve
```

后端启动时使用直连地址创建 `openhaven_state` 和 `async_tasks` 表，并迁入旧任务表中的记录，运行时使用连接池地址读写台账和任务状态。连接角色需要有建表权限。`.env` 已加入 Git 忽略规则，不要把连接字符串写入前端代码。

`async_tasks` 以 `task_id` 为主键，用 `task_type` 区分 `application` 和 `article_read`；通用列保存 `status`、`created_at`、`updated_at`、`finished_at`，各任务原有字段保存在 `data` JSONB 中。旧任务表保留作为迁移来源，新任务统一写入 `async_tasks`。

用户基本信息包含姓名、联系方式、邮箱、身份证号、性别、出生年月、民族、籍贯、政治面貌、最高学历学位、本硕博学校与专业及代码、最高学历起止时间；意向培养方向不保存。资料按当前本机系统账号关联到 `openhaven_users.id`，PostgreSQL 的 `candidate_info.user_id` 为主键及外键；服务端自动识别账号，不接受浏览器传入用户 ID。所有资料用 Fernet 加密后写入 `candidate_info.encrypted_data`；未配置 PostgreSQL 时保存在本地 `.openhaven/state.json` 的按用户加密字段。启动时自动将原单用户记录归属当前系统账号，并移除旧明文列。密钥保存在 `.openhaven/profile.key`，稳定用户 ID 保存在 `.openhaven/local-user-<UID>.id`（均为 0600）；请一并备份。多实例部署时可通过 `OPENHAVEN_PROFILE_KEY` 指定同一密钥，并保留相同用户 ID 文件。本机服务仍按单个运行服务的系统账号识别用户，不提供浏览器账号登录。

其他招聘网站可按实际表单修改 [examples/job_site.example.json](examples/job_site.example.json) 的域名和选择器。命令行投递默认读取已保存的用户基本信息；`--contact` 可用 JSON 文件覆盖其中的字段，例如 `{"name":"张三"}`。命令行投递示例：

```bash
PYTHONPATH=src python3 -m openhaven apply \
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
