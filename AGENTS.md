# tv-flow: 智能家庭电视源自愈、多源测活与自动分发管道

`tv-flow` 是为家庭智能电视打造的流媒体生命周期治理管道：多上游镜像自愈抓取、两段式 HLS 与二跳点播穿透测活、纯 Java JAR 结构校验、熔断回滚保护、原子分发至本地 Caddy（LAN / IPv6）与 GitHub/Gitee 公网镜像，并支持滴答巡检雷达健康上报。

---

## 核心命令与场景

| 场景 | 命令 | 说明 |
| :--- | :--- | :--- |
| **全量抓取与测活** | `tv-flow run` | 动态测速选出最快 `okhttp` 公网镜像，抓取直播与点播底座并全链路测活，生成 `mom-live.m3u`、`pro-live.m3u`、`box-lan.json`、`box-ipv6.json`、`box.json` 与 `health.json`。 |
| **点播快速刷新** | `tv-flow run --vod-only` | 跳过千路直播测活并复用 TTL 内的本地 `spider.jar`/`e.xml`，约 10 秒刷新点播与去广告配置。 |
| **强制刷新静态资产** | `tv-flow run --vod-only --force-refresh` | 忽略 12h TTL 强制重新下载并校验 `spider.jar` 与 `e.xml`。 |
| **查看运行健康摘要** | `tv-flow status [--json]` | 输出最近一次运行状态、耗时、默认首页站点、频道数与 LAN/IPv6/WAN 三端地址。 |
| **独立端到端验收** | `tv-flow verify [--strict] [--json]` | 校验三端 JSON 契约、`spider.jar` ZIP/DEX 纯 Java 结构与 MD5、`.lkg` 快照、Caddy LAN、正规 HTTPS `20143` 证书链与 `/` 403 最小暴露，以及公网镜像 `okhttp` 可用性。 |

---

## 稳定性与架构原则

1. **防写坏熔断器、`.lkg/` 快照与全链路原子发布（Zero Broken Publish）**：
   - `safety.min_mom_channels`（默认 15）、`safety.min_vod_sites`（默认 3）、`safety.min_alive_cms`（默认 2）：当外网瞬断或上游异常导致新测活结果低于阈值时，熔断器自动拦截写回，保留上一版健康文件不被空表覆写；
   - 健康轮次自动保存不可变快照至 `output/.lkg/`；即使主缓存被误删/截断且远端同时不可达，也自动从 `.lkg/` 恢复 `spider.jar`、`e.xml` 与三端配置；
   - 所有产物写入 `output/` 及同步到 `/vol1/1000/docker/caddy/site/tv/` 均走 `mkstemp + fsync + os.replace` 原子替换，杜绝电视读到半截 JSON。
2. **结构级 JAR 校验与真实吞吐公网镜像自愈**：
   - `validate_spider_jar()` 真实解析 ZIP 完整性与 `classes.dex` 爬虫类表，拦截损坏包及含原生 `.so` 防盗锁的 JAR（`forbid_native_guard: true`），并将精选站点与 DEX 类表交叉校验，杜绝缺失类报错；
   - 每次运行以电视真实 `okhttp/3.15` UA 并发拉取 `256KB` `spider.jar` 实测吞吐与 `PK` 魔数（规避慢速限流陷阱），从 3 路镜像（`githubproxy.cc` / `gh-proxy.org` / `cdn.gh-proxy.com`）自动择优写入公网 `box.json`。
3. **两段式直播探针与零盲区点播穿透探针**：
   - 直播探针（`probers.probe_stream`）穿透校验 `.m3u8` 与首个 `.ts` 媒体分片非空可下载，含单任务总耗时硬上限；
   - 点播探针（`probers.probe_vod_sites`）对爬虫执行真实 TLS 校验 + COS/OSS 内层 `domain`/`enabled` 二跳穿透 + `embedded_probe_urls` 硬编码域名测活（零未测活播放爬虫），对 6 路直连 CMS（非凡/光速/虎牙/金鹰/豪华/百度云）执行多关键词真实搜剧与分片下载实测并按延迟排序；默认首页置顶 `苹果 • APP` 与 `非凡影视 (直连)`。
4. **正规 HTTPS 最小暴露、单点调度与滴答静默雷达**：
   - 外网 IPv6 经 Caddy `20143` 端口提供正规 Let's Encrypt HTTPS（`https://fn.zongqir.com:20143/tv/box-ipv6.json`），仅放行 `/tv/*` 与 `/health`，关闭目录浏览，根目录与 `/reader/*` 显式返回 `403`；
   - 由本地 Dagu (`tv_flow_daily_probe`) 每日凌晨 04:00 唯一执行：`probe_and_generate`（带 `--notify-dida`）→ `verify_outputs`（18 项门禁失败阻断推送）→ `push_to_git_remotes`（GitHub 强制走 `ssh.github.com:443` + `timeout 60` 防端口 22 卡死）；
   - 健康时静默更新滴答巡检雷达（`priority=0`，零打扰），异常或熔断时提权告警（`priority=3`）。

---

## 目录结构

```text
tool/tv-flow/
├── .dagu/tv_flow_daily_probe.yaml # 本地 Dagu 每日 04:00 三阶段自愈、验收与推送工作流
├── .github/workflows/update.yml   # 云端手动触发入口 (workflow_dispatch)
├── AGENTS.md                      # 本规范指南
├── README.md                      # 项目说明
├── bin/tv-flow                    # argc 规范全局 CLI 包装器 (run / status / verify)
├── config/config.yaml             # 上游源、白名单、点播配置与熔断安全阈值
├── output/                        # 生成的 M3U / 三端 box JSON / health.json（大文件缓存 gitignore）
├── tests/test_tv_flow.py          # 单元测试（名称清洗、JAR 校验、二跳解析、排序与熔断器）
└── src/tv_flow/                   # 模块化核心引擎
    ├── models.py                  # 数据模型、M3U 解析与原子文件 I/O
    ├── net.py                     # 代理检测、okhttp 动态镜像选优、ZIP/DEX 校验与 TTL 缓存
    ├── probers.py                 # HLS 两段式探针、爬虫二跳探针与 CMS 全链路探针
    ├── builder.py                 # 站点筛选排序、三端 JSON 构建、熔断器与 Caddy 原子发布
    ├── verify.py                  # 独立验收、状态汇总与滴答巡检雷达上报
    ├── core.py                    # 编排引擎入口 (TvFlowEngine)
    └── cli.py                     # 命令行子命令入口
```
