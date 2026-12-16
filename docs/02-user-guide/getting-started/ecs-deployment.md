# 小内存 ECS 部署规范

## 输入与输出

输入为当前 TradingAgents-CN 后端源码、已构建的 frontend/dist，以及服务器独立保存的账号和密钥。输出为同一 HTTPS 入口下的前后端服务、独立 MongoDB/Redis 持久化存储及健康检查。复用 installer/run_server.py 的静态文件托管，不新增前端业务入口。

## 行为和兼容性

- 镜像在本地构建为 linux/amd64；构建上下文只包含 Git 跟踪文件、此次新增文件和前端构建产物，排除本地环境、数据库、日志和密钥。
- 使用独立 Compose 项目 tradingagents-cn，不启动或修改 MoneyManager 服务、定时任务和 OpenD。
- 后端内存上限 896 MiB，MongoDB 384 MiB（WiredTiger 缓存 256 MiB），Redis 64 MiB（数据上限 32 MiB）。日志轮转，数据使用独立命名卷。
- WORKER_MAX_CONCURRENT 新增正式配置，默认 3 保持原行为；ECS 设置为 1，用户及全局并发也设为 1。
- 启动基础信息同步遵守 SYNC_STOCK_BASICS_ENABLED；默认开启保持原行为，关闭时启动和定时全量同步均不执行。
- ECS 关闭所有外部数据自动同步/轮询，不影响手动查询；OpenD 保持可选且默认不启用。100 股票的空闲部署不产生行情、板块、搜索、LLM 调用；手动分析仍按既有流程消耗配额。
- 独立 Caddy 入口发布 80/443，使用现有公网 IP 的短期 ACME 证书；内存上限 64 MiB，证书使用独立卷。后端仅内部网络访问。
- MongoDB/Redis 不发布主机端口，使用随机密码；管理员按用户指定账号密码首次初始化。生产 JWT/CSRF 密钥随机生成，仅保存于服务器权限 600 的 .env。
- 不迁移本地数据库或密钥，不覆盖其他项目存储；回退时仅停止本项目，不删除持久化卷。

## 验收

验证 Compose 配置、依赖一致性、前端构建和 OpenD 回归测试；生产验证首页、静态脚本、SPA 路由、/api/health、管理员登录与认证接口。记录镜像摘要、校验和、空闲内存、OOM 状态和磁盘余量。空闲验收不代表完整分析峰值验收；未配置模型密钥时应明确标记分析链未验收。A/HK/US 在线行情验证分别记录现状和阻塞，不将模拟数据当作通过。

## 2026-12-14 发布验收

- ECS：i-uf6b471uev880hlez2ly，部署目录 `/opt/tradingagents-cn`。访问地址 `https://47.100.0.155`，HTTP 308 跳转 HTTPS。独立 Compose 项目已启动，web/MongoDB/Redis 健康，Caddy 正常运行。
- 安全组原先缺少 443 入站，已仅新增 TCP 443 HTTPS 规则；主机防火墙未修改。Let's Encrypt 短期 IP 证书已签发，浏览器无证书警告。
- 已从本机公网验证 `/api/health` 返回 200、3.0.3；浏览器成功显示登录页。通过公网 HTTPS 验证用户指定的 admin 密码，登录、`/api/auth/me`、首页、dashboard/settings SPA、JS 文件均为 200。密码和令牌未写入记录。
- 本地 Linux 容器同样通过完整启动及登录检查，227 个 Python 依赖一致；前端 vue-tsc/Vite 构建通过，26 项 OpenD 回归测试通过。WORKER_MAX_CONCURRENT=1 配置及非法零值验证通过；启动全量同步受关闭开关约束的检查通过。
- 镜像：`tradingagents-cn/web:ecs-20261214`，摘要 `sha256:f206a7b35de37ffb5a7706779b37f41d2a0876bcecad3d1e791bc0289ff80fb8`。基础源码 HEAD 为 `7f7afac61695d599edb7b579af004c236d940aa2`，包含本地 OpenD 可选源及本次部署修改，尚未提交。
- SHA256：web 包 `311daede0bd171844bb5519350982db27b97178ba97c54dffc34d1e9cf86ccd3`；数据服务镜像包 `10d6c06e8294fe6347aa89d8ce993ba7ce888e1ced69f4d3909aa8d1c6b9df79`；源码包 `34c51baa57944885362680c2a7e8426d1ad0cdf4f5eda92049046fce559a3da7`。上传后全部校验一致，远端临时镜像包已删除，镜像及数据卷保留；源码归档保留。
- 空闲容器占用：web 417.6 MiB、MongoDB 184.7 MiB、Redis 8.3 MiB、Caddy 31.7 MiB，总计约 642 MiB；整机可用约 594 MiB、Swap 未使用。四个新容器均 OOM=false、重启次数 0。清理后磁盘余量约 3.7 GiB。以上为单次空闲快照，不代表完整分析峰值。
- MoneyManager 五个业务容器保持停止，七个定时任务未恢复，OpenD 和原有独立 admin 容器保持运行。
- A 股：页面/API 部署验证通过，未配置模型 Key，未运行在线股票分析。港股/美股：可选 OpenD 代码和模拟回归通过，OpenD 未启用，真实行情查询及完整分析均未验收；现有前端市场限制本次未修改。未执行任何批量行情、搜索或模型调用。

## 运维

在 `/opt/tradingagents-cn` 执行 `docker compose ps`、`docker compose logs --tail=100 web` 检查服务。配置只保存在该目录权限 600 的 `.env`，更新后使用 `docker compose up -d --no-build --pull never` 应用。停止仅使用 `docker compose stop`，不删除卷。应用账号存储在 MongoDB，`ADMIN_DEFAULT_PASSWORD` 仅在空库首次创建管理员时使用，后续改密码使用原有认证接口。

## 登录页默认账号提示移除（2026-12-14）

- 登录页不展示默认管理员账号、默认密码及对应修改密码提示；删除整个提示表单项，避免空白占位。
- 保持现有登录接口、表单校验与账号配置行为。此变更不产生行情、搜索或模型调用。
- 验收：前端构建通过；远端登录页加载的新登录组件资源不包含原默认账号提示；健康检查正常。

- 发布验收：vue-tsc/Vite 构建通过；公网 index.html 和 Login-BFbYkb2_.js 与本地新构建逐字节一致，登录组件不含默认账号/密码提示，/api/health 返回 200。静态文件在线更新，未重启后端。回退包为 `/opt/tradingagents-cn/frontend-before-login-tip-removal-20261214.tar.gz`。
