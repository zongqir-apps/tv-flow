# tv-flow

家庭智能电视（Android TV / 创维 / FongMi / OK影视）点播与直播源自愈、全链路测活、熔断防污染与三端自动分发管道。

## 核心稳定性机制

- **防写坏熔断器 + `.lkg/` 不可变自愈快照 + 原子发布**：直播频道数或点播站点数/存活 CMS 数低于阈值（`config/config.yaml` `safety.*`）时自动熔断保留上一版健康输出；健康轮次自动落盘不可变快照至 `output/.lkg/`，即使主缓存损坏且远端双断也可自动还原；`output/` 与 Caddy 同步全程采用 `tmp + fsync + os.replace` 原子替换；
- **纯 Java JAR 校验 + DEX 类表交叉检查**：拒绝损坏 ZIP 及含原生 `.so` 锁的 JAR，保证创维电视与电脑端全平台兼容，并自动剔除 JAR 中不存在的爬虫类；
- **真实 JAR 吞吐 `okhttp` 公网镜像自愈**：每次运行以电视真实 `okhttp/3.15` UA 并发拉取 `256KB` `spider.jar` 测速 3 路公网镜像（`githubproxy.cc` / `gh-proxy.org` / `cdn.gh-proxy.com`，已剔除限速 48KB/s 的 `wget.la`），自动选最快满速镜像写入公网 `box.json`；
- **零盲区全链路真实测活**：直播穿透校验 `.m3u8` + `.ts` 媒体分片；点播爬虫覆盖 COS/OSS 内层 `domain` 二跳与 `embedded_probe_urls` 硬编码域名真实 TLS 校验（自动淘汰 500 假活与失效 CDN 墓碑如 `漫国`、`巴士`、`蓝鸟`）；6 路直连 CMS（非凡/光速/虎牙/金鹰/豪华/百度云）执行多关键词真搜剧 + `.ts` 分片下载并按延迟排序，注入 18 条切片去广告 `rules` 与 118 条 `ads`；
- **可观测、正规 HTTPS 与实弹自愈门禁**：输出 `health.json`，提供 `tv-flow status` 与 18 项 `tv-flow verify --strict`（含 `20143` 真实证书链校验与 `/` 403 最小暴露审计）；Dagu 每日 04:00 执行「自愈 → `verify` 门禁 → 443 SSH 防卡死双推」，并向滴答巡检雷达静默报心跳（异常时提权唤醒）。

## 三端订阅地址

- **家里局域网（1ms 秒开）**：`http://192.168.0.116:20180/tv/box.json`
- **外网 IPv6 正规 HTTPS 直连 NAS（仅放行 `/tv/*`，其余返回 403）**：`https://fn.zongqir.com:20143/tv/box-ipv6.json`
- **公网通用（IPv4/IPv6 全通，3 路高吞吐镜像冗余）**：
  - 主地址：`https://gh-proxy.org/https://raw.githubusercontent.com/zongqir-apps/tv-flow/main/output/box.json`
  - 备用镜像前缀：`https://githubproxy.cc/`、`https://cdn.gh-proxy.com/`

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
