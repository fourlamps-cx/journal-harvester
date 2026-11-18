# journal-harvester — 整刊批量文献下载（多人协作版）

把"某本期刊近 N 年全部文章"清成清单，再按 **OA 免费通道 → 校园网机构订阅（真浏览器）**
两层漏斗批量下 PDF，manifest 全程记账、断点续跑。多人协作：主控枚举+预标记一次，
大家按刊**领任务**，各自在本机下载，定期打包回传统一汇总。

## 新人上手（10 分钟）

1. **装 Python 3.11+**（勾选 Add to PATH），然后：
   ```
   pip install requests openpyxl
   ```
   要跑订阅层（CDP 真浏览器）再加：`pip install playwright`
2. **拿工具**：clone 本仓库，或解压主控发给你的 zip。
3. **配置**：复制 `config.example.toml` 为 `config.toml`，把 `me.name` 改成你的名字。
4. **领刊**：
   ```
   harvest list              REM 看有哪些刊、谁领了
   harvest claim 7           REM 按编号领，或 harvest claim Genetics
   ```
   领完 `git commit` + `push`（冲突 = 别人先领了，`git pull` 后重选）。
5. **下载**：
   ```
   harvest run               REM OA 层：自动、无需浏览器、挂着就行
   harvest report            REM 跑完出汇总，看 ok/paywalled/failed
   ```
6. **回传**：
   ```
   harvest pack              REM 把你名下所有刊的 PDF 打 zip + sha256
   ```
   zip 放到主控指定的地方（网盘/拷盘），主控统一入库文献库。

## 订阅层（CDP 真浏览器，Elsevier/Cloudflare 实战版）

OA 层拿不到的（Elsevier/Wiley/Elsevier 托管刊等），用**校园网/VPN + 持久真浏览器**下。
Cloudflare Turnstile 人机验证**不能自动破解**（不打码、不伪造、不轮换代理绕过）；
本工具的做法是「**一次人工验证 + 持久 profile 复用 + 自动检测续跑**」——最接近全自动的合规方案：

1. **起持久浏览器**（二选一；独立 profile 保留机构登录 + 过验证 cookie，窗口别关）：
   - 双击仓库根目录 `启动CDP浏览器.bat`
   - 或 `harvest browser`（自动探测 Edge/Chrome、端口复用，起过就复用）
   - 脚本会自动给 profile 写入「**下载 PDF 而非自动打开**」偏好（`always_open_pdf_externally`）：
     Elsevier 的 PDF 会以下载事件落地，脚本才能抓到字节（2026-11-19 实测，内联渲染拿不到 body）
2. 在弹出的浏览器里打开任意一篇 ScienceDirect 文章，确认页头显示机构名
   （如 Sun Yat-Sen University，机构认证生效）；如弹 Cloudflare 验证**手动点一次**——
   验证 cookie 会留在这个 profile，之后同域下载通常不再拦。
3. 批量下载（保持浏览器开着）：
   ```
   harvest cdp                 REM 自己名下的刊按 manifest 跑
   harvest cdp --journal JDS   REM 只跑某本
   harvest cdp --dois 10.1016/j.jgg.2026.04.014   REM 临时几篇，不用领刊
   ```
   遇验证页会**自动轮询等待**（默认 180s，`--verify-wait` 可调）：你在浏览器里过一次验证，
   下载事件触发后自动存盘、自动跑下一篇，**不需要人回来敲回车**。
4. `harvest report` 出汇总。

实现细节（Elsevier 必须这样，裸构造 URL 会 403）：`cdp_fetch.py` 自动从 Crossref 补 PII →
进文章页解析**带 md5 token 的 pdfft 直链** → 真页面导航触发下载；落盘前校验 %PDF- magic；
manifest 写回**保留全部列**（oa_url/topic 等不丢）。

## 中文刊

**2026-11-19 实测边界**（挑了 3 家验证）：

- **Crossref 注册、Elsevier 托管的中文刊**（Journal of Integrative Agriculture、JGG 等）：
  与英文刊同一条漏斗——`harvest doi` OA 层（实测 epmc/unpaywall 对 JIA 不收录，正常落空）
  → 落空后 `harvest cdp --dois <doi>`（实测 JIA 1025KB、JGG 1786KB 均 ok）。**能自动下**。
- **纯中文核心刊**（遗传 10.16288、畜牧兽医学报 10.16831、中国畜牧杂志等）：DOI 注册在国内
  （ISTIC/万方/CNKI），**Crossref 查无 → `harvest doi` 元数据层即断**，走下面两条通道。
- **万方**：`wanfang_crawl.py` 只读枚举题录（实测畜牧兽医学报「遗传育种」栏目 1 页 10 条落 CSV；
  用法 `python harvester\legacy\wanfang_crawl.py --out-dir <目录> --journal "畜牧兽医学报:xmsyxb:遗传育种" --max-pages 2`，
  万方 id 规律：拼音缩写，栏目名各刊不同，试错即知；复用 9222 持久浏览器）。PDF 不在脚本范围。
- **知网**：保持**人工批量**（风控红线，不要写脚本自动点！）——题录导出 + 回填工具照旧：
  检索页全选 → 导出 EndNote（每批 500）→ `cnki_manifest.py parse --export xxx.txt --out manifest.csv`；
  结果页分批勾选（每批 ≤50）→ 下载 zip 解压 → `cnki_manifest.py match` 回填。
- 纯中文刊自有站的 OA 全文（如 xmsyxb.com）脚本暂不覆盖：官网手动下，或按需给
  `legacy/02_download_pdfs.py` 的 `direct_urls()` 加对应前缀直链。

## 检索（先看量再决定下多少）

**英文刊用英文关键词，中文刊用中文关键词**（检索按题名匹配）：

```
REM 两组词，组内 OR、组间 AND：题名含 (genetic|breeding) 且含 (pig|cattle)
harvest search --topic "genetic,breeding,development" --animal "pig,cattle,sheep" --all

REM 满意了就打标（写 topic 列），之后只下命中行：
harvest search --topic "..." --animal "..." --all --tag
harvest run --topic-only

REM 导出命中清单人工过目：
harvest search --topic "..." --animal "..." --all --out hits.csv
```

`--journal Animals` 精确匹配单刊；`--match any` 改为任一组命中即可；中文刊示例：
`harvest search --topic "遗传,育种,发育" --animal "猪,牛,羊" --journal cn_yc`。

## 密钥（各自申请，绝不入库）

| 密钥 | 谁需要 | 怎么申请 | 放哪 |
|---|---|---|---|
| OpenAlex API key | 只有主控（预标记用） | openalex.org 注册（免费，送 $1/天额度） | `secrets/api_key.txt` 里写一行：`openalex 你的key` |

`secrets/` 目录已在 .gitignore 里。**任何人不得把 key 提交进 git、贴进群、写进文档。**

## 主控操作

```
harvest enumerate --issn 0888-7543 --out slug            REM 单刊枚举（近10年）
harvest precheck                                          REM 全 corpus 预标记（需 OpenAlex key）
harvest merge                                             REM 收各人 zip 后统一校验入库（人工+03脚本）
```

注意：**per-ISSN 视图会撒谎**（期刊换登记记录后旧 ISSN 停更，返回 0 或偏少）——
枚举完先看量级；量级不对就用 Europe PMC 反查一篇近年文章看它真实挂的 ISSN。
刊名模糊匹配易错配（Animal→Animals），拿不准直接给 ISSN。

## 目录结构

```
corpus/<任务名>/manifests/   主控产出并入库的清单（含 OA 预标记 oa_url 列）
workspace/<任务名>/pdfs/     你下载的 PDF（按刊分目录，不入库）
workspace/<任务名>/outbox/   harvest pack 的 zip（回传用）
ASSIGNMENTS.toml             分配表（入库）
config.toml                  你的个人配置（不入库）
```
