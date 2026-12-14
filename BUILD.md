# BUILD — CLI / MCP / Skill 三种形态

本仓库是 `journal-harvester` 的**工具源码**。同一套代码可以按三种形态使用：
命令行（CLI）、MCP stdio 服务器、Agent Skill。三者共用 `harvester/` 与 `config.toml`，
不要各自复制一份下载逻辑。

> MCP 与 Skill 是**薄包装**：它们只负责把参数转给 `harvester/`。本仓库自带 CLI；
> MCP/Skill 的参考实现在配套项目目录（`MCP/`、`SKILLs/`），也可以按下面的接口自行放置。

## 0. 运行环境

- Python **3.11+**（`tomllib` 需要 3.11；本机验证用 3.12）
- 必需依赖：`requests`、`openpyxl`（枚举）
- 可选依赖：
  - `playwright`：浏览器 CDP 兜底 / OA 浏览器下载
  - `pymupdf`：EPMC XML → PDF 转录兜底
  - `mcp>=2.0`、`psutil`：MCP 服务器

```bash
python -m pip install requests openpyxl
python -m pip install playwright pymupdf
python -m playwright install chromium   # Playwright 自带浏览器（CDP 模式连本机 Edge/Chrome 时可不装）
```

## 1. CLI（`harvest`）

入口：

```text
<REPO_ROOT>/harvest.cmd                 # Windows 包装（python harvester\cli.py %*）
<REPO_ROOT>/harvester/cli.py            # 主入口
```

初始化与自检：

```bash
cd <REPO_ROOT>
python harvester/cli.py init
python harvester/cli.py list
```

产物：

- Windows 可直接分发整个仓库（排除 `secrets/`、`workspace/`、`.git/`）
- 或只分发 `harvester/` + `harvest.cmd` + `config.example.toml` + `README.md`

## 2. MCP server（stdio）

参考实现位于项目布局：

```text
<AGENT_ROOT>/MCP/journal-harvester-mcp/server.py
<AGENT_ROOT>/MCP/journal-harvester-mcp/requirements.txt
```

依赖：

```bash
python -m pip install "mcp>=2.0.0" psutil
```

启动（手动调试）：

```bash
python <AGENT_ROOT>/MCP/journal-harvester-mcp/server.py
```

MCP 客户端配置（stdio）：

```jsonc
{
  "mcpServers": {
    "journal-harvester": {
      "type": "stdio",
      "command": "<PYTHON>",
      "args": ["<AGENT_ROOT>/MCP/journal-harvester-mcp/server.py"],
      "env": {
        "JOURNAL_HARVESTER_ROOT": "<REPO_ROOT>",
        "HARVESTER_API_KEY_FILE": "<SECRETS_DIR>/api_key.txt",
        "UNPAYWALL_EMAIL": "<your-real-email>"
      }
    }
  }
}
```

工具（19 个）：

- 查询/分配：`jh_status / jh_init / jh_list / jh_claim / jh_release / jh_search / jh_filter`
- 下载：`jh_run / jh_cdp / jh_browser / jh_doi / jh_tdm / jh_oa`
- 主控：`jh_enumerate / jh_precheck`
- 汇总：`jh_report / jh_pack`
- 任务：`jh_job_status / jh_job_list`

`jh_cdp` 的自动顺序：**Elsevier TDM API → PMC/仓储 OA → CDP 浏览器**。
`jh_tdm` 不需要浏览器；`jh_oa` 需要 9222 持久浏览器（会自动启动）。

## 3. Skill（`journal-bulk-harvester`）

参考实现位于项目布局：

```text
<AGENT_ROOT>/SKILLs/科研/literature/search/journal-bulk-harvester/
├── SKILL.md
└── scripts/
    └── harvest.py        # 自动定位 <REPO_ROOT> 并转发到 harvester/cli.py
```

安装到 Agent 的共享 skills 目录（Windows 用 Junction，Unix 用 symlink）：

```powershell
# Windows
New-Item -ItemType Junction `
  -Path "$env:USERPROFILE/.minimax/skills/journal-bulk-harvester" `
  -Target "<AGENT_ROOT>/SKILLs/科研/literature/search/journal-bulk-harvester"
```

```bash
# macOS / Linux
ln -s "<AGENT_ROOT>/SKILLs/科研/literature/search/journal-bulk-harvester" \
      "$HOME/.minimax/skills/journal-bulk-harvester"
```

Skill 的启动器会按以下顺序找工具根目录：

1. `$JOURNAL_HARVESTER_ROOT`
2. `<AGENT_ROOT>/tools/journal-harvester`（默认布局）
3. 相对脚本位置的 `../../../tools/journal-harvester`

## 4. 发布/打包

### 只发 CLI

```powershell
Compress-Archive -Path harvester,harvest.cmd,config.example.toml,README.md,BUILD.md `
  -DestinationPath journal-harvester-cli.zip -Force
```

### 发 MCP

把 `<AGENT_ROOT>/MCP/journal-harvester-mcp/` 与 `<REPO_ROOT>/` 一起打包；
客户端配置里的 `JOURNAL_HARVESTER_ROOT` 指向 `<REPO_ROOT>`。

### 发 Skill

把 `SKILL.md` + `scripts/harvest.py` 打成 skill 目录；`JOURNAL_HARVESTER_ROOT`
指向解压后的工具根目录即可。

> 任何形态都 **不要把 `secrets/`、`config.toml`、`workspace/`、`.mcp_jobs/` 打进公开包**。

## 5. 注册网站

| 服务 | 用途 | 地址 |
|---|---|---|
| Elsevier Developer Portal | TDM API key（订阅 PDF） | https://dev.elsevier.com/ |
| Unpaywall | OA 仓储副本查询（真实邮箱） | https://unpaywall.org/ |
| OpenAlex | OA/PMC 元数据 | https://openalex.org/ |
| Crossref | 题录/PII/ISSN 枚举 | https://www.crossref.org/ |
| PubMed Central / NCBI | PMC OA 副本 | https://www.ncbi.nlm.nih.gov/pmc/ |
| Europe PMC | OA 全文/XML 兜底 | https://europepmc.org/ |
| 项目仓库 | 源码 / issue | https://github.com/fourlamps-cx/journal-harvester |

密钥只放 `secrets/`（gitignored），不要提交。

## 6. 环境变量

| 变量 | 用途 |
|---|---|
| `JOURNAL_HARVESTER_ROOT` | 工具根目录（默认按 `server.py` / 启动器相对定位） |
| `JOURNAL_HARVESTER_JOBS` | MCP 后台任务日志目录（默认 `<ROOT>/.mcp_jobs`） |
| `HARVESTER_API_KEY_FILE` | 指定 `api_key.txt` 路径（优先于默认 `secrets/`） |
| `JOURNAL_HARVESTER_SECRETS_DIR` | 指定 secrets 目录 |
| `ELSEVIER_API_KEY` | Elsevier TDM key（也可写在 `secrets/api_key.txt` 的 `TDM_elsevier <key>`） |
| `TDM_MIN_INTERVAL` | TDM 请求最小间隔秒数（默认 1.5；高频请求会被 Elsevier 重置连接） |
| `UNPAYWALL_EMAIL` | Unpaywall 必需的真实邮箱 |
| `EXPECTED_INSTITUTION` | 可选：机构页头校验文本（默认只看 `Brought to you by`） |

## 7. 通道成功率报告

```bash
python harvester/channel_report.py \
  --manifests corpus/<task>/manifests \
  --out-dir reports/<task>
```

产出：

- `channel_report.md`：状态分布、各通道 ok 数/失败数/成功率
- `failed_dois.csv`：仍 failed/paywalled 的 DOI 清单（含期刊、通道、note）

## 8. 禁止事项

- 不自动破解 Cloudflare / CAPTCHA；订阅内容只走机构订阅、TDM API、OA/仓储副本。
- 不把 key、cookie、token、机构账号、个人路径写进 README/代码/提交。
- 不把 `secrets/`、`config.toml`、`workspace/` 打进公开仓库。
