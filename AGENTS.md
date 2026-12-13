# tv-flow: 智能家庭电视源自愈、多源测活与自动分发管道

`tv-flow` 是为家庭智能电视打造的流媒体生命周期治理管道：多上游抓取、异步并发测活、长辈/极客分级修剪、自动生成高可用 M3U 与点播配置，并结合 GitHub Actions 实现无人值守每日自愈与 Gitee 国内极速镜像推送。

---

## 核心命令与场景

| 场景 | 命令 | 说明 |
| :--- | :--- | :--- |
| **全量抓取与测活** | `tv-flow run` | 并发拉取上游直播与点播底座，测活各频道流与点播接口，生成 `mom-live.m3u`、`pro-live.m3u`、`box-lan.json`、`box-ipv6.json`、`box.json`。 |
| **点播快速刷新** | `tv-flow run --vod-only` | 跳过千路直播测活，10 秒内同步点播底座、去广告规则并刷新多端配置。 |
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
3. **点播引擎与三端配置交付**：
   - 自动同步上游 `qist/tvbox` 纯 Java `spider.jar`（1.77MB 零原生 `.so` 锁，132 个爬虫类，缓存至本地 Caddy `/tv/spider.jar` 并动态校验 MD5）与 `jsm.json` 精选免登录高清直连爬虫站（剔除网盘扫码、看球与失效相对路径），叠加端到端搜剧与分片实测通过的直连 CMS XML 接口作兜底；
   - 自动注入 `jsm.json` 中的 `m3u8` 切片级去广告 `rules`（过滤 `#EXT-X-DISCONTINUITY` 插播广告）与 `ads` 广告域名拦截；
   - 同步输出三端配置：`box-lan.json`（家庭局域网 `192.168.0.116:20180`）、`box-ipv6.json`（外网 IPv6 `fn.zongqir.com:20180`）与 `box.json`（公网 `gh-proxy.org` 兼容 `okhttp` UA 全网通用）。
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
