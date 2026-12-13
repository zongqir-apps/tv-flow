# tv-flow

家庭智能电视（Android TV / 创维 / FongMi / OK影视）点播与直播源自愈、全链路测活、熔断防污染与三端自动分发管道。

## 核心稳定性机制

- **防写坏熔断器 + 原子发布**：直播频道数或点播站点数低于阈值（`config/config.yaml` `safety.*`）时自动熔断，保留上一版健康输出不被空表覆盖；`output/` 与 Caddy 同步全程采用 `tmp + fsync + os.replace` 原子替换；
- **纯 Java JAR 校验 + DEX 类表交叉检查**：拒绝损坏 ZIP 及含原生 `.so` 锁的 JAR，保证创维电视与电脑端全平台兼容，并自动剔除 JAR 中不存在的爬虫类；
- **动态 `okhttp` 公网镜像自愈**：每次运行以电视真实 `okhttp/3.15` UA 并发测速候选 GitHub 镜像，自动切换最快可用镜像写入公网 `box.json`；
- **全链路真实测活**：直播穿透校验 `.m3u8` + `.ts` 媒体分片；点播爬虫执行 COS/OSS 内层 `domain` 二跳穿透测活，CMS 执行多关键词真实搜剧 + `.ts` 分片下载并按延迟排序，同时注入切片级去广告 `rules` 与 `ads`；
- **可观测与自动告警**：输出 `health.json`，提供 `tv-flow status` 与 `tv-flow verify --strict`；Dagu 每日 04:00 执行「自愈 → `verify` 门禁 → 443 SSH 防卡死双推」，并向滴答巡检雷达静默报心跳（异常时提权唤醒）。

## 三端订阅地址

- **家里局域网（1ms 秒开）**：`http://192.168.0.116:20180/tv/box.json`
- **外网 IPv6 直连 NAS**：`http://fn.zongqir.com:20180/tv/box-ipv6.json`
- **公网通用（IPv4/IPv6 全通）**：`https://gh-proxy.org/https://raw.githubusercontent.com/zongqir-apps/tv-flow/main/output/box.json`

## 常用命令

```bash
# 全量刷新（直播 + 点播 + 缓存同步）
tv-flow run --concurrency 50

# 仅刷新点播与三端配置（复用 TTL 缓存，约 10 秒完成）
tv-flow run --vod-only

# 查看健康摘要与三端地址
tv-flow status

# 端到端独立验收（CI / Dagu 门禁）
tv-flow verify --strict

# 运行单元测试
.venv/bin/python -m unittest discover -s tests -v
```
