# MoviePilot-Plugins (totobo)

MoviePilot 第三方插件仓库：自研插件 + 对上游插件的二开修复版。
兼容 MoviePilot v2 / v3 插件市场机制：在 MP「设定 → 自定义插件仓库」添加本仓库地址即可：

```
https://github.com/totobo/MoviePilot-Plugins
```

> **V3 用户（MoviePilot >= 3.0.0）**：本仓同时提供 `package.v3.json` + `plugins.v3/`，
> MP 会按主版本自动选取（V2 索引里对应条目已标 `"v3": false`，不会误装旧实现）。
> V2 用户继续用 `package.v2.json` + `plugins.v2/`，两套代码独立维护。

## 插件列表

### SubscribeEpisodeGuard — 订阅集数守卫（自研；V3 3.0.0 / V2 1.1.0）
解决：**周更剧刚开播时 TMDB 季集数不全，订阅按旧集数下完即被误判"完成"结项，
之后 TMDB 涨集数但已完成订阅无复活机制，缺集永远漏追。**

- 实时保护（默认开"结项急刹"）：MP 结项前一票否决（挂官方事件 `SubscribeCompletionCheck`），
  命中"疑似过早完成"规则时阻止结项，订阅继续存活等 TMDB 追平；另有可选的
  "集数缓兵"（`SubscribeEpisodesRefresh` 完成判定前 +1 拖住）；
- 每日巡检：每日 09:30 回扫近 N 天已结项电视剧订阅，比对 TMDB 当前集数，
  集数上涨仍有缺口 → 通知，可选自动重新订阅；
- 处理记录详情页：插件管理 → 本插件 → 详情，展示运行状态、今日拦截/观察待确认/巡检缺口统计，
  与否决/观察/放行/缓兵/巡检/复活的逐条判定记录（保留 90 天 / 500 条）；另有 `GET /api/v1/plugin/subscribeepisodeguard/logs` 供外部拉取；
- **安装后默认停用**：进入插件配置勾选启用、选好模式并保存后才生效；首次启用建议保持**观察模式**（只记日志不干预），确认判定无误后切生效模式；
- 保守判定：仅电视剧、非手动集数、宽限期内（从 max(订阅创建, 剧集首播) 起算，提前订阅未开播剧不失效）、TMDB 未完结、最新集在播窗口内才拦截；
- 要求 MoviePilot >= v2.15.0；回滚 = 界面禁用插件，零数据改动。

### SubscribeGroupFix — 订阅规则自动填充·修复版（二开；V3 3.0.0 基于 SubscribeGroup 3.0.0 / V2 2.8.7-fix.3）
上游功能（下载后固化订阅条件 / 按二级分类预填规则），修复三处：

1. **死规则修复**（上游 issue：[thsrite/MoviePilot-Plugins#364](https://github.com/thsrite/MoviePilot-Plugins/issues/364)）：
   上游把识别词**替换后**的占位符文本（如 `60FPS→60帧`）拼进 include 正则，
   而订阅过滤匹配的是种子**原始标题**（只有 `60FPS`），规则永不命中，订阅静默停摆。
   本修复对候选正则先用原始种子标题自匹配校验，不通过则降级为仅制作组名并告警。
2. **多季固化**：固化去重键从 `类型:tmdbid` 改为 `类型:tmdbid:季号`，多季剧第二季可正常填充。
3. **识别词还原（fix.3）**：不再简单丢弃被替换信息——用 apply_words/词表反查 + 锚点差分
   把 `60帧` 还原为原始标题里的 `60FPS`，保住精度；规则形式升级为同现断言
   `(?=.*60FPS)(?=.*HHWEB)`（不限词序，组名前置排版也能命中）。还原不了仍走降级链路，
   自匹配闸门始终兜底：宁缺毋滥，绝不写死规则。

> 与原版 `SubscribeGroup` 配置前缀、类名、目录均不同，可共存，但建议**卸载原版后再装本修复版**，避免双插件同时固化互相覆盖。

## 目录结构（MP 市场标准，v2 / v3 双轨）

```
├── package.v2.json                  # v2 插件索引
├── package.v3.json                  # v3 插件索引（system_version >=3.0.0）
├── plugins.v2/
│   ├── subscribegroupfix/           # SubscribeGroupFix 2.8.7-fix.3
│   │   └── __init__.py
│   └── subscribeepisodeguard/       # SubscribeEpisodeGuard 1.1.0
│       └── __init__.py
├── plugins.v3/
│   ├── subscribegroupfix/           # SubscribeGroupFix 3.0.0（media_source/media_id）
│   │   └── __init__.py
│   └── subscribeepisodeguard/       # SubscribeEpisodeGuard 3.0.0
│       └── __init__.py
└── icons/
```

## 开发 / 发布

- 目录名 = 插件类名小写（MP 加载器要求）
- 索引 `package.v2.json` / `package.v3.json` 中 key 为插件 ID（类名）
- 版本号变更写进对应插件的 `history`
- **v2 / v3 双轨**：V3 实现只放 `plugins.v3/`，`package.v3.json` 条目声明 `system_version: ">=3.0.0"`；
  V2 条目保持 `"v3": false`（V3 宿主不会回退加载旧实现）。两套代码不混改。
- V3 实现优先用稳定入口：`app.sdk.*`、`app.db.oper.*`；媒体身份统一 `media_source + media_id`
  （`resolve_media_identity` / `build_media_key`），不要再读写 `tmdbid`。
- SubscribeEpisodeGuard 附单元测试：
  `python3 tests/test_guard.py`（stub MP 依赖，本地直接可跑；当前覆盖 V2 实现）

## License

- `subscribegroupfix` 衍生自 [thsrite/MoviePilot-Plugins](https://github.com/thsrite/MoviePilot-Plugins)（GPL-3.0），沿用 GPL-3.0；
- `subscribeepisodeguard` 同为 GPL-3.0。
