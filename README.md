<p align="center">
  <img src="assets/banner.svg" alt="QQGroupArchive" width="100%">
</p>

<p align="center">
  <strong>将 QQ 群聊的本地记录转换成可查询、可分析的结构化数据。</strong>
</p>

<p align="center">
  <a href="README.en.md">English</a> · 中文
</p>

`Windows` · `Python 3.12` · `FastAPI` · `v0.1.0`

## 项目简介

QQGroupArchive 是一个 Windows 本地群聊归档工具。它通过已登录的经典版 QQ 客户端调用自带的消息记录导出功能，把原生 TXT 转换为 JSON，并提供本地 HTTP API。适用于个人授权归档、数据整理，以及后续的本地信息检索和分析。

本项目无需操作 QQ 的加密数据库，也不会代替你登录 QQ。它是独立项目，并非腾讯或 QQ 官方产品。

### 支持的功能

- 输入群号，定位并核验目标群聊，经 QQ 原生功能导出记录。
- 支持群聊列表滚动、跨分类定位；身份无法确认时停止。
- 本地 API 使用 Bearer Token 和群聊授权名单。
- 导出任务异步排队、串行执行，避免互相干扰。
- TXT 转结构化 JSON，支持多行正文、时间范围、分页及空历史。
- 返回任务状态、记录数、文件路径、大小和 SHA-256。

**关于“全部记录”：** 导出范围取决于 QQ 客户端当时能够导出的记录，不代表服务端的完整聊天历史，也不会恢复已删除的消息。图片、语音、视频和附件本体不在当前版本的支持范围内。

## 工作原理

```mermaid
flowchart LR
    A["本地调用方"] --> B["FastAPI · Token 及群号授权"]
    B --> C["串行导出队列"]
    C --> D["QQ 桌面客户端"]
    D --> E["原生 TXT"]
    E --> F["记录解析"]
    F --> G["JSON · 时间筛选 · 分页"]
    G --> A
```

导出阶段通过 Windows UI Automation 与正常桌面交互实现，原始文件及处理结果保存在本机。不使用云端聊天记录接口。

## 快速开始

### 1. 准备环境

- Windows 桌面，已验证 Windows 11。
- 正常安装的 64 位 Python 3.12。
- 已登录的 **经典版 QQ 9.7.25（29417）**。当前仅在该版本及已测试的 UI/DPI 布局下验证。
- 屏幕保持解锁；导出期间避免干扰鼠标和键盘。

在项目根目录打开 PowerShell：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. 设置本地配置

```powershell
Copy-Item .\api_config.example.json .\api_config.json
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
```

打开 `api_config.json`，将生成的随机 Token 写入 `token` 字段，并把 `authorized_groups` 设置为你明确有权导出的群号列表。

| 配置字段 | 说明 |
| --- | --- |
| `token` | 本地 API 认证密钥，至少 16 字符；用 `secrets.token_hex(32)` 生成。`CHANGE_ME`、`REPLACE_WITH` 等已知占位值会被拒绝 |
| `authorized_groups` | 本机授权群号列表 |
| `data_dir` | 导出的 TXT 和任务产物路径 |
| `export_timeout_seconds` | 导出执行时限（示例配置为 300 秒） |
| `seed_exports` | 可选：本机已授权 TXT 的群号到路径映射 |

示例配置仅用于说明，不能直接启动；加载配置时会拒绝占位 Token。**不要向仓库提交真实配置、Token、群号或导出的数据。**

### 3. 启动服务

```powershell
.\start_api.bat
```

按正常用户权限运行，不需要管理员权限。脚本通常使用正常安装的 Python 3.12；如安装路径不同，可用环境变量 `QQ_API_PYTHON` 指定解释器绝对路径。不要在受限的 Low 完整性上下文中执行桌面自动化。

启动成功后，在本机访问 [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)，点击 **Authorize**，填入本地 Token。关闭终端会停止服务。

## API

所有业务接口需要 `Authorization: Bearer <token>`；服务入口仅监听 `127.0.0.1:8000`。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/health` | 查询服务、队列状态及 `data_dir_ready` |
| POST | `/exports` | 提交群聊导出任务 |
| GET | `/exports/{task_id}` | 查询任务状态 |
| GET | `/groups/{group_id}/messages` | 查询最近成功导出的消息 |

`/health` 的 `data_dir_ready` / `data_dir_error` 反映数据目录可用性。数据目录暂时不可用时 worker 不会退出：当前任务结构化返回 `failed`，恢复目录后下一任务可继续。

以下 PowerShell 示例使用虚构群号，请替换为本机已授权的群号。

```powershell
$cfg = Get-Content .\api_config.json -Raw | ConvertFrom-Json
$headers = @{ Authorization = "Bearer $($cfg.token)" }
$base = "http://127.0.0.1:8000"
$group = "123456789"

Invoke-RestMethod "$base/health" -Headers $headers

$request = @{ group_id = $group } | ConvertTo-Json
$task = Invoke-RestMethod "$base/exports" -Method Post `
    -Headers $headers -ContentType "application/json" -Body $request

Invoke-RestMethod "$base/exports/$($task.task_id)" -Headers $headers
```

稍后再次查询任务。状态为 `succeeded` 时，`result.output_path` 指向原生 TXT。若只需完整原始记录，可以直接在本机读取该文件。

查询结构化记录：

```powershell
Invoke-RestMethod "$base/groups/$group/messages?page=1&page_size=100" -Headers $headers
```

还可添加 `start_time`、`end_time`（ISO 8601，包含边界，未指定偏移时按 UTC+8），`page_size` 范围为 1–500。返回结构包含 `messages`、`total`、`pages`、`source` 等字段。

单条合成消息示例：

```json
{
  "sequence": 1,
  "timestamp": "2026-01-01T09:00:00",
  "sender_name": "示例成员",
  "sender_id": "12345",
  "sender_type": "uin",
  "content": "这是一条合成测试消息。",
  "has_text": true
}
```

## 项目结构

```text
QQGroupArchive/
├── .gitignore
├── README.md
├── README.en.md
├── CHANGELOG.md
├── assets/
│   └── banner.svg
├── qq_api.py                 # HTTP API、鉴权、串行任务队列
├── qq_exporter.py            # 群号核验与原生导出编排
├── qq_ui.py                  # Windows UI Automation 辅助层
├── qq_txt_parser.py          # TXT 解析、筛选与分页
├── start_api.bat
├── start_api.ps1
├── api_config.example.json
├── requirements.txt
└── tests/
    ├── conftest.py
    ├── test_api.py
    └── test_exporter_offline.py
```

## 测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

公开测试使用合成数据和模拟导出器，无需导出真实聊天记录。Windows 自动化依赖需要正常安装。

此前开发阶段已实测原生导出、滚动定位及真实 HTTP 端到端流程。公开版本不包含真实聊天数据或私人调试产物。不同 QQ 版本、主题和 DPI 可能影响 UI 自动化。

## 安全与使用边界

- 仅处理自己有权访问并导出的内容；谨慎处理群成员隐私。
- 业务接口限定本机授权群号。不要通过反向代理或公网开放服务。
- 生成的聊天文件为明文；自行妥善保存，不要提交到 GitHub。
- 默认关闭 HTTP 访问日志（`access_log=False`）。任务结果包含本机绝对 `output_path`；若自行启用调试/访问日志、代理或进程日志，其中可能含真实群号、本机路径或错误上下文，应按本机敏感数据保护，不要公开发布。
- 身份核验失败不会写出原始诊断副本，也不返回标题摘要或字符形状，仅返回必要的计数与长度。导出只写入本任务独占的临时目录，验证通过后才以不覆盖方式提交；失败时仅清理该临时路径。
- 群号无法核验时可能返回 `SCAN_INCOMPLETE`，不会将不确定结果视为成功。
- 导出器不读取账号密码、登录凭据或 QQ 加密数据库。

## 已知限制

- 任务队列和最新快照索引暂存内存。服务重启后，动态导出的文件仍在磁盘，但需通过配置 seed 或再次导出才能由 API 查询。
- 目前为本机单用户模式，无任务取消、云同步和多进程部署支持。
- 未实现图片/文件附件本体保存、实时消息监听或服务端历史恢复。
- Windows UI 自动化取决于实际客户端布局、前台状态与权限；不承诺兼容其他 QQ 版本。
- 原生 TXT 格式有歧义，正文恰好与合法消息头同形时可能影响解析。

## 版本规划

| 版本 | 计划 |
| --- | --- |
| v0.1.0 | 本地原生导出与查询 API |
| 下一阶段 | 持久化档案索引、增量整理和稳定性改进 |
| 后续探索 | 本地搜索、摘要与语言模型分析 |

欢迎在提交问题时提供脱敏的错误码、操作环境和最小复现，不要附真实群聊内容、Token 或运行配置。
