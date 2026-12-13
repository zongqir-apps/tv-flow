# tv-flow: 智能家庭电视源自愈、多源测活与自动分发管道

`tv-flow` 是为家庭智能电视打造的流媒体生命周期治理管道：多上游抓取、异步并发测活、长辈/极客分级修剪、自动生成高可用 M3U 与点播配置，并结合 GitHub Actions 实现无人值守每日自愈与 Gitee 国内极速镜像推送。

---

## 核心命令与场景

| 场景 | 命令 | 说明 |
| :--- | :--- | :--- |
| **全量抓取与测活** | `tv-flow run` | 并发拉取上游源，异步测活各频道流地址，剔除死链并生成 `mom-live.m3u` 与 `pro-live.m3u`。 |
| **指定并发度执行** | `tv-flow run --concurrency 30` | 调整并发协程数量以适应不同的网络带宽条件。 |
| **指定自定义配置** | `tv-flow run -c <path>` | 指定外部 YAML 配置文件路径。 |

---

## 架构原则与输出规范

1. **分级修剪原则（长辈与极客物理隔离）**：
   - **长辈版 (`output/mom-live.m3u`)**：
     - 严格受控于 `mom_whitelist`（央视 CCTV-1~16、4K 与核心省级卫视）；
     - 频道数量严格限制在 20~25 个；
     - 每个频道仅保留当前响应延时最低的 1 个健康流节点，杜绝线路选择与杂乱垃圾频道。
   - **资深全量版 (`output/pro-live.m3u`)**：
     - 包含全量 4K、超清体育、地方台；
     - 每个频道保留 2 条高可用备用流。
2. **多上游冗余与两段式深度探针**：
   - 聚合 `CCSH/IPTV`、`best-fan/iptv-sources`、`zbds`、`fanmingming/live` 多上游，GitHub 代理异常时自动降级 `gh-proxy.com` / `ghproxy.net` 镜像；
   - 两段式 HLS 深度探针：校验 `.m3u8` 后继续穿透验证首个 `.ts` 媒体分片返回 200/206 且非空视频字节；对裸 IPv4 中转施加轻微惩罚，优先保留国内 IPv6 与 CDN 域名流。
3. **点播直连探活与本地静态缓存**：
   - 无代理直连实测点播 CMS XML 接口（非凡、光速、无尽、360），过滤屏蔽站或验证页；
   - 自动下载并校验 `pg.jar`（动态计算 MD5）与 `e.xml` 缓存至本地 Caddy (`/vol1/1000/docker/caddy/site/tv/`)，消除电视端超时与死链。
4. **单点调度与双端推送**：
   - 由本地 Dagu (`tv_flow_daily_probe`) 每日凌晨 04:00 唯一调度触发（GitHub Actions 仅保留 `workflow_dispatch` 手动入口）；
   - 测活重构后原子提交并推送至 GitHub 与 Gitee。

---

## 目录结构

```text
tool/tv-flow/
├── .github/workflows/update.yml # GitHub Actions 定时自愈与 Gitee 镜像推流
├── AGENTS.md                    # 本规范指南
├── README.md                    # 项目说明
├── bin/tv-flow                  # argc 规范全局 CLI 包装器
├── config/config.yaml           # 上游源与长辈白名单配置
├── output/                      # 生成的 M3U / JSON 文件
│   ├── mom-live.m3u
│   ├── pro-live.m3u
│   └── vod-config.json
├── pyproject.toml               # Python 依赖与项目配置
└── src/tv_flow/                 # 核心引擎代码
    ├── cli.py
    └── core.py
```
