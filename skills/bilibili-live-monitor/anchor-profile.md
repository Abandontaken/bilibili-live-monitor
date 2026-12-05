# 主播画像与公会只读查询

使用 `bili-live anchor-profile` 免登录只读查询单个 B 站主播的基础画像与 LAPLACE 公会信息，向 stdout 输出标准化 JSON。该命令不启动 Chrome、不读取登录态、不修改采集进程或数仓。

```bash
# 示例 ID 为占位值；传入 --uid 或 --room-id 之一即可。
bili-live anchor-profile --uid 100001 --pretty
bili-live anchor-profile --room-id 123456 --with-history
bili-live anchor-profile --uid 100001 --skip-laplace
```

## 双层数据源与口径

1. **Layer 1：B 站官方非 WBI 公开接口（`bilibili_official`）**
   - 通过 `web-interface/card`、`live_user/v1/Master/info`、`room/v1/Room/get_info`、`guardTab/topList` 与 `rank/getFansMembersRank` 获取实时昵称、头像、签名、粉丝数、投稿数（`archive_count`）、直播间状态/分区、粉丝勋章、粉丝团总人数与大航海舰长总数。
   - 仅传 `--room-id` 时，先调用 `Room/get_info` 反查 `uid`。
2. **Layer 2：LAPLACE 增强层（`laplace_enrichment`）**
   - 调用 `workers.vrp.moe/laplace/bilibili-user/{uid}` 与 `live-guild-2025-bls/{uid}` 补齐 B 站官方不公开的公会历史归属（`guild_current` / `guild_history`，上游来自第三方公示站 `metishon.com`）、MCN 信息与 BLS 公会字段。
   - `guild_observed_at_utc` 与 `guild_history[*].updated_at_utc` 语义为 `observed_fetch_time`（第三方抓取时间），不代表主播实际签约或解约日期。
   - 传入 `--with-history` 时附带查询 `live-guards-history/{uid}` 与 `fans-history-vtbs/{uid}`。这两条接口依赖 `vtbs.moe` 收录名单，未收录主播返回 `status: "unindexed_in_vtbs"`，不视为整次查询失败。
3. **人气分口径**：`summary.laplace_popularity_score` 仅在粉丝数、粉丝团人数与舰长数齐全时计算，公式为 `followers + 100 * fan_club + 1000 * guards`。

## 边缘质询熔断与合规边界

- 若 `workers.vrp.moe` 返回 HTTP `403` / `429`（含 `cf-mitigated` 或 `x-vercel-mitigated`），命令**立即熔断并停止后续第三方请求**，不自动重试或绕过质询；同时照常输出完整的 `bilibili_official` 数据，并将 `laplace_enrichment.status` 标为 `challenge_blocked`（或 `partial_challenge_blocked`）。
- 批量查询场景应控制低频串行（建议 `0.5–1 req/s`）并在私有 `.local/` 目录做本地缓存，不要把外部联网抓取塞入 `warehouse sync` 离线批处理。
- 真实主播查询结果与缓存只留在私有目录，不提交至公开仓库。
