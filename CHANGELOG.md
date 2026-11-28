# Changelog

本文件记录对外可见的变更。行为变更必须同时 bump `_manifest.json` 的 `version`
与 `config.py` 的 `SUPPORTED_CONFIG_VERSION`（两处必须一致）。

## 0.2.1 — 2026-11-28

**与 cv_lyric_context 划清边界 + 修正反爬结论。** 无破坏性变更：工具名、配置项、manifest id 均不变。

### 变更

- 三个工具描述写清能力边界：`vc_lookup` 返回摘要与链接，**不含歌词原文与逐项创作署名**；
  `vc_list` 只给成员名；`vc_works` 走作品模板、可能滞后于站点最新编辑，不含歌词与署名。
- `vc_lookup` 命中歌曲类词条时追加一行能力边界提示，用于防幻觉（别把摘要当歌词、别编作词作曲）。
  判定用后缀强信号（分类名以「歌曲」「曲」「的音乐作品」结尾），**不复用** `works_service`
  的 `_WORK_CATEGORY_MARKERS`——那套含「曲艺」会把人物页判成歌曲，且漏掉「殿堂曲/传说曲」。
  提示只在 `ok` 分支出现：候选列表里没有分类数据，加了会指错条目。
- 运行时输出与工具描述**不点名**其它插件：插件被卸载后，点名就变成误导；
  所以写的是能力边界，而不是「请改用某个工具」。README 的「分工」一节属文档层，允许点名。
- `AuthBlocked` 增加 `status` 属性；567 仅在响应体是 HTML 拦截页时视为反爬，
  否则仍按可重试的传输错误处理（567 也可能是 WAF 瞬时拒绝，误判会白白放弃一次查询）。
  错误文案带实际状态码，不再写死 403。

### 修正

- README 反爬章节与 `client.py` / `sites/vcpedia.py` 的 docstring：删除「浏览器 UA 必 403、
  非浏览器才放行」的结论——2026-11-28 实测已不成立。改为实测矩阵：浏览器 UA、`curl/*`、
  空 UA、`Go-http-client`、`Scrapy` 与本插件 UA 均为 200，只有 `python-requests/*` 收到
  567 + HTML 拦截页。结论改为「黑名单式拦截，策略随时变」。
- 删除「cv_lyric_context 的解题器去根路径找 challenge、已失效」的错误描述：其现版本
  从 403 页解析 `anubis_challenge`、sha256 找 nonce、调 pass-challenge 并复用 JWT cookie，
  实现是有效的。本插件仍不解题，只保留明确的 403/567 报错。

### 测试

- 新增：567 + HTML → `AuthBlocked` 且不重试、`status == 567`；567 + JSON → 重试；
  403 携带 `status`；`looks_like_song` 正反例（含「曲艺家」「歌曲列表」「根据歌曲改编的作品」）；
  歌曲词条输出含提示行、角色词条不含。

## 0.2.0 — 2026-11-28

**改名 + 站点适配层 + 本地轻索引。**

### 破坏性变更

- 插件标识 `org.orge-8.vcpedia-wiki` → `org.orge-8.vc-knowledge`，显示名「VCPedia 词条查询」→「中V 知识查询」。
  **真机升级必须删除旧目录 `plugins/vcpedia-wiki/`**，两个插件并存会各自打一遍站点请求。
- 工具改名：`vcpedia_lookup` / `vcpedia_list` / `vcpedia_works` → `vc_lookup` / `vc_list` / `vc_works`。
  调用方（人设提示词、自定义指令）里的旧工具名需要同步改。
- 配置新增 `[site]` 与 `[index]` 两节；`config_version` 升到 `0.2.0`，旧配置文件需重新生成。

### 新增

- `sites/`：站点描述层（`SiteSpec` = 地址 + UA + 许可 + 能力位）。VCPedia 从硬编码常量
  变成可配置项，`api_base_override` 支持指向镜像。
- 主备站点回落：`[site].fallbacks` 逗号分隔。默认站网络故障或查不到时依次尝试备用站；
  **未实现的站点名直接报错**，不静默跳过。默认空 = 行为与 0.1.0 一致。
- `index/`：本地轻索引（标题 / 重定向指向 / 分类名），sqlite 落在 `ctx.paths.data_dir`。
  `on_load` 后后台建立，`on_unload` / 配置重载时取消；未就绪时工具照常走在线搜索。
  同步带每源游标、限速、连续失败熔断与断点续跑（编排纪律借鉴 mohobot）。
- `vc_lookup` 用索引把口语写法换成准确标题（「教主」→「ilem」），命中不了走原搜索路径。
  搜索链路的判定逻辑未改，索引坏了不会把查询带偏。
- `vc_works` 增加能力位检查：站点未声明 `supports_works` 时返回「当前数据源不提供作品清单」，
  避免换站后按 V 圈分类关键词静默误判。

### 变更

- 只存元数据、不存正文：VCPedia 内容为 CC BY-NC-SA 3.0 CN（NC 禁商用），
  索引只保存标题、重定向指向与分类名。README 新增「许可与数据边界」一节。
- 403 文案由插件组装（含站点名与反爬原因），不再透传异常消息。

### 保持不变（含明确的不做）

- 仍是纯 Tool 型：不注册命令、不调聊天能力，`capabilities` 为空数组。
- 不做 wikitext 解析、不做正文入库、不做跨来源字段级合并（词条正文没有可对齐的字段）。
- 不给工具加 `site` 参数：站点选择属运维配置，模型对站点差异无认知。
- 萌百与 CVSA 只留注册位与文档说明，未实现（萌百本机 TLS 握手失败未定性；CVSA 是结构化 API）。

## 0.1.0 — 2026-11-27

首个版本：`vcpedia_lookup` / `vcpedia_list` / `vcpedia_works` 三个工具，
基于 VCPedia MediaWiki API，非浏览器 UA 绕过 Anubis，硬截断 + 报总数，不翻页。
