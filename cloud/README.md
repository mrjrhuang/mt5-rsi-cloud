# 云端 RSI 邮件提醒（GitHub Actions，0 元）

把本地看板的「1 分钟 RSI 规则 + 邮件通知」搬到 GitHub 的免费云端定时任务上跑：
**本地电脑关机、没开 MT5 也能收到邮件**。

```
GitHub Actions 定时（每 6 分钟，TZ=北京时间）
  └─ cloud/runner.py
       ├─ 取最近 90 根 1 分钟 K 线（Twelve Data 免费 Key，失败回退 Yahoo）
       ├─ 从「上次处理到的 K 线」之后逐根重放 Wilder RSI（与本机 MT5 口径一致）
       ├─ rules/rule_engine.py 判定（边沿触发 + 冷却 + 静默时段，与本机同一套代码）
       ├─ 命中 → notify/email_notifier.py 走 QQ 邮箱 SMTP 发 HTML 邮件
       └─ 状态（规则命中 + bar_cursor）存 cloud/state.json，由 actions/cache 跨次恢复
```

预算：每轮 3 个品种 = 3 次请求，每天约 240 轮 ≈ **720 次/天**，在 Twelve Data 免费额度
（800 次/天、8 次/分钟）以内。

## 目录

```
.github/workflows/rsi-alert.yml   定时任务定义（每 6 分钟 + 手动触发）
cloud/cloud_config.yaml           云端配置（已按本机 6 条 RSI 规则预填，直接可用）
cloud/cloud_config.example.yaml   带占位符的模板
cloud/runner.py                   巡检入口（规则引擎/邮件/状态全部复用看板代码）
cloud/providers.py                行情数据源适配（Twelve Data / Yahoo）
cloud/__init__.py
remote/                          云端本地管理：GitHub REST 客户端、状态管理、一键部署器（v1.17）
  ├─ github_api.py
  ├─ manager.py
  └─ deployer.py
ui/cloud_dialog.py               云端提醒管理窗口与部署向导（v1.17）
```

> 看板**运行**不依赖 `cloud/`（云端脚本只在 GitHub Actions 上执行），但 v1.17 起通过
> `remote/` 与 `ui/cloud_dialog.py` 提供「本地管理云端」的能力；整体删除 `cloud/`、
> `.github/`、`remote/` 与管理入口后，盯盘看板本身仍可正常启动。

## 最快方式：看板内一键部署与管理（v1.17）

不用命令行、不用手工 git push：

1. 点看板页脚「● 云端 未配置」按钮，或右键看板 / 托盘菜单「云端提醒…」→
   「部署 / 重新部署…」。
2. 填 **GitHub Token**（需 `repo` + `workflow` 权限）、**仓库名**（默认 `mt5-rsi-cloud`）、
   **Twelve Data Key**；QQ 邮箱授权码若本机已配置会自动带出；可勾「部署后发测试邮件」。
3. 部署器自动：创建/复用**公开**仓库 → 只上传云端运行所需的最小文件集（清空邮箱等隐私
   字段并校验无密钥泄漏）→ 用仓库公钥加密写入两个 Secrets → 启用定时任务 → 可选发测试邮件。
4. 成功后 `config.yaml` 的 `cloud_remote.repo` 写入仓库名，Token / Key 只存本机加密的密钥
   存储；管理窗口即可查看连通性、仓库、定时任务、最近运行与 Secrets。

管理窗口按钮：`测试邮件`（验证 SMTP 链路）、`试运行`（真实评估但不发信/不改状态）、
`立即巡检`（立刻正常跑一次）、`开启/关闭云端提醒`（启停 GitHub Actions 定时任务）、
`打开 Actions 页面`、`刷新`。页脚按钮颜色即连通性（绿/灰/橙/红），悬停看详情。

## 手工部署步骤（备选）

### 1. 准备两个密钥

| Secret 名 | 内容 | 必须 |
|---|---|---|
| `MT5_DASHBOARD_EMAIL_PASSWORD` | QQ 邮箱 **SMTP 授权码**（邮箱设置 → 账户 → POP3/IMAP/SMTP 服务 → 生成授权码，16 位字母；不是 QQ 密码） | 是 |
| `TWELVEDATA_API_KEY` | Twelve Data 免费 API Key（twelvedata.com 注册即得，约 10 秒） | 推荐 |

不配 `TWELVEDATA_API_KEY` 时会走 Yahoo Finance，但 GitHub 的机房 IP 常被 Yahoo 403/429 限流，
不稳定；**强烈建议配 Twelve Data**，它是免费额度里少有的「1 分钟 + 黄金现货 + 美股 ETF + 加密」都有的源。

### 2. 建仓库并推送

仓库要 **Public（公开）**：私有仓库的免费 Actions 额度只有 2000 分钟/月，每 6 分钟一轮要跑 7000+
分钟，不够。公开仓库 Actions 分钟数不限。

把 `mt5_dashboard` 目录本身当作仓库根目录（`.github/workflows/` 必须在仓库根下才会被识别）：

```bash
cd mt5_dashboard
git init
git add .github cloud config.yaml requirements.txt main.py ui collector rules notify ...  # 或 git add .
git commit -m "add cloud rsi alert"
git branch -M main
git remote add origin https://github.com/<你的账号>/<仓库名>.git
git push -u origin main
```

`cloud_config.yaml` 里有你的 QQ 邮箱地址（发件/收件），公开仓库别人能看到；不想暴露就把
`notify.email.sender / recipients` 改成占位符，再把真实地址放到 Secrets，用环境变量注入：

- 仓库 `Settings → Secrets and variables → Actions` 里新增 `MT5_CLOUD_EMAIL_TO`（收件人，多个用英文逗号）、
  `MT5_CLOUD_EMAIL_FROM`（发件人）；workflow 的 `env:` 已注入这两个变量，配置后即可覆盖。
- SMTP 授权码本身永远只放 Secret，配置文件里只有环境变量名（`password_env`）。

### 3. 配置 Secrets

GitHub 仓库 → `Settings → Secrets and variables → Actions → New repository secret`，添加第 1 步的两个 Secret。

### 4. 验证

1. 仓库 → `Actions` → 左侧 `RSI 云端提醒` → `Run workflow`：
   - 勾 **test_email** → 只发一封测试邮件，验证 SMTP 与授权码（最快的一步）；
   - 勾 **dry_run** → 拉真实行情、跑规则并打印结果，但不发邮件、不改状态；
   - 都不勾 → 正常巡检一次（第一次会顺便建立基线并生成缓存状态）。
2. 点开一次运行记录，日志里应能看到：

```
[cloud] 配置：cloud/cloud_config.yaml｜state：.../cloud/state.json
[cloud] 邮件：启用｜SMTP smtp.qq.com:465｜收件 你的邮箱
[XAUUSDc 1m] Twelve Data·XAU/USD 取回 90 根，处理 90 根（最新 2027-01-01 09:30:00）
...
[cloud] 完成：3 个品种正常评估｜触发 0 条｜发送 0 封邮件｜错误 0 条
```

3. 之后不用再管，定时任务每 6 分钟自动跑。也可以看 `cloud/state.json` 的缓存是否在更新
   （`Actions` 页面每次运行的 cache 步骤）。

### 5. 本地不联网试跑（可选）

在 `mt5_dashboard` 目录执行，配好两个环境变量后可直接跑真实的巡检/测试邮件：

```powershell
$env:TWELVEDATA_API_KEY = "..."
$env:MT5_DASHBOARD_EMAIL_PASSWORD = "..."
python cloud/runner.py --test-email      # 测试邮件
python cloud/runner.py --dry-run         # 只看结果
```

## 行为说明与限制

- **延迟**：GitHub 定时任务最小粒度 5 分钟，这里设 6 分钟（省额度），加上调度抖动，邮件一般
  在穿越后的 **6~12 分钟**内到。`runner.py` 会把上次之后的新 K 线**逐根重放**，所以即使 RSI
  在两次运行之间冲上 70 又跌回 60，也会补发一封（触发时间显示的是那根 K 线的时刻）。
- **盘中那根也会算**：与本地看板一致，正在形成的 1 分钟 K 线也计入 RSI；若信号来自未收盘的
  K 线，邮件正文会注明「盘中未收盘，收盘后可能回落」。
- **只支持 1 分钟 RSI 规则**：`cloud_config.yaml` 里其它周期、价格类、账户类（浮亏 / 净值 /
  掉线）规则会被自动跳过并在日志里写明原因——账户类数据只有本机 MT5 才有。
- **数据源与本机的差异**：`XAUUSDc` 用 Twelve Data 的 `XAU/USD`（黄金现货），`USTECc` 用
  `QQQ`（纳指 100 ETF，免费的 `NDX` 指数需付费），`BTCUSDc` 用 `BTC/USD`。与券商 CFD 报价有
  细微点差，**RSI 数值可能与本机 MT5 有零点几到 1 的偏差**，可能在阈值附近一台触发、一台不触发。
  需要更贴近本机可在 `symbols:` 里换代码（如 `GC=F` / `NQ=F` 走 Yahoo）。
- **不要两处同时发同一组提醒**：上云后把**本地** `config.yaml` 的 `notify.email.enabled` 改成
  `false`（本地桌面提醒、音效、看板都不受影响），避免收到两封重复邮件；云端邮件标题前缀是
  `[MT5 盯盘·云端]`，本地是 `[MT5 盯盘]`，便于区分和过滤。
- **首次运行只建基线**：第一次跑只把当前命中状态记为基线，不补发启动前已经满足条件的旧穿越；
  重放的 90 根窗口内发生的新穿越仍会提醒。
- **状态丢失的代价很小**：状态靠 `actions/cache` 跨次保存，若缓存被清（仓库 60 天无活动、
  手动清除缓存等），下一次运行会重新建基线——最多漏掉一次穿越，不会重复轰炸。
- **安静时段**：`quiet_hours` 按北京时间判断（workflow 里设了 `TZ: Asia/Shanghai`），默认关闭。
- **QQ 邮箱收信**：QQ 邮箱可能把这类邮件丢进「垃圾邮件」，第一次收到后请点「不是垃圾邮件」，
  或建一条收信规则标记为重要。
- **额度**：Twelve Data 免费 800 次/天；每个品种 1 次请求/轮。加品种或加密到 6 分钟以内都要重算，
  超过会收到 429，日志会写「触发限流」，本轮该品种跳过（不影响其它品种）。
- **GitHub 会在仓库连续 60 天没有提交时自动停用定时任务**（会发邮件提醒），到 `Actions` 页面点
  `Enable workflow` 即可恢复；偶尔推一次提交也能保持启用。
- **不会下任何交易单**：云端只做只读行情与发邮件，没有任何下单能力。

## 常见问题

| 现象 | 处理 |
|---|---|
| `测试邮件发送失败：授权码不正确` | Secret `MT5_DASHBOARD_EMAIL_PASSWORD` 里填的是 QQ **授权码**（16 位字母），不是密码；并确认已开启 SMTP 服务 |
| `Twelve Data API Key 无效或未配置` | 检查 Secret 名字是否为 `TWELVEDATA_API_KEY`，workflow 的 `env:` 是否把它注入 |
| `接口返回 HTTP 403`（走的是 Yahoo） | GitHub 机房 IP 被 Yahoo 限流，配置 `TWELVEDATA_API_KEY` 即可绕开 |
| 一直 `行情停滞…本轮跳过` | 对应市场休市（黄金/纳指周末休市），或数据源延迟；开市后自动恢复 |
| 日志显示 `[跳过] xxx：周期 5m 暂不支持` | 云端只跑 1m 周期，这类规则请留在本地看板 |
| 想手动立即检查一次 | `Actions → RSI 云端提醒 → Run workflow`（不勾选项即正常巡检）；或直接在看板云端管理窗口点「立即巡检」 |
| 想暂停/恢复云端提醒 | 看板云端管理窗口点「关闭云端提醒」/「开启云端提醒」，或到 Actions 页停用/启用 workflow |
| 一键部署失败 | 看部署向导的步骤日志：Token 需 `repo` + `workflow` 权限、仓库需可创建、网络需能访问 api.github.com；失败不会改动本地配置 |
