# ECS 每周选股

任务使用北京时间。周六 08:00 开始，每 5 分钟检查一次上游文件。周六 12:00 之后允许先处理已到的市场。周日 14:00 更新资料，16:30 冻结名单，17:30 起通过飞书发送摘要、PDF 和 Excel。工作日 09:00 检查待补发的报告。

## 运行环境

程序目录为 `/opt/weekly-ai-screener`。宿主机通过 systemd 调用 `deploy/weekly/run`，复用 TradingAgents Web 镜像和 Docker 网络。上游目录 `/data/moneymanager/weekly-screening` 只读挂载。报告和锁文件存放在 `/data/weekly-ai-screener`。脚本从 Web 容器读取 MongoDB 配置，从已有飞书应用配置读取接收群和鉴权信息。

在该目录保留部署时安装的 deps 依赖目录和 fonts 中文字体目录。依赖包括 pymongo、requests、beautifulsoup4、exchange-calendars、openpyxl 和 WeasyPrint。离线验收还使用 pypdf。飞书客户端由宿主机的 `/opt/moneymanager-weekly/app` 提供。

## 运维

在程序目录执行以下命令。

```bash
systemctl status weekly-ai-screener.timer
journalctl -u weekly-ai-screener.service -n 30 --no-pager
bash deploy/weekly/run -m weekly.runner --check
```

余额检查使用 MongoDB 中已启用的 DeepSeek 密钥。余额不可用时任务暂停，收到有效输入后每小时重试，最晚到周日 16:30。充值后可运行上面的检查。周报页面位于 `/api/reports/weekly/home`，使用报告所属账号登录。手动启动 `systemctl start weekly-ai-screener.service` 会遵守时间窗口、费用预算和飞书发送配置。

每周任务首次运行时保存配置快照。默认预算 50 元，按模型高峰单价预留，成功返回后按用量核算，计费结果未知时保留预留额。校验去重后，按市场取命中规则数量最高的三个不同档位，同档全部保留，不足三档全部保留。仅对这些股票采集资料和评分，复盘原始池指进入研究的股票。技术筛选原始池合计超过 100 只时使用 DeepSeek Flash 分市场初筛，每个市场默认深研 10 只，最多入选 5 只。缺少证据时允许空榜。周末刷新可额外复核每个市场 2 只。深研使用 Flash 和 V4 Pro，模型调用记录在 weekly_screening_calls，预算记录在 weekly_screening_costs。

暂停调度可执行 `systemctl disable --now weekly-ai-screener.timer`。正在运行的任务会继续执行。恢复调度用 `systemctl enable --now weekly-ai-screener.timer`。
