# astrbot_plugin_find_mom

一个三合一的群内抽签插件：**找妈妈 / 吃什么 / 抽二次元老婆**。三者各自独立开关、群白名单、每日次数与统计，互不干扰。

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE)
[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.16-6f42c1)](https://github.com/AstrBotDevs/AstrBot)

| 功能 | 触发词 | 说明 |
|---|---|---|
| 找妈妈 | `找妈妈` | 抽一位 BanG Dream 女声优当今天的妈妈（乐队 + 饰演角色 + 配图） |
| 吃什么 | `吃什么` | 从 364 道菜单里抽一道今日外卖（带配图）；支持 `吃什么 烧烤` 按分类定向抽、`吃什么 大餐` 点名大餐 |
| 抽二次元老婆 | `抽二次元老婆` | 从远程图库抽一位二次元老婆，BanG Dream 角色走彩蛋通道 |

```
小明，你今天的妈妈是寺川爱美，小宝宝要乖乖听她的话哦~（来自乐队：Poppin'Party，饰演角色：户山香澄）
今日剩余次数：2次
```

```
小明，今天就吃黄焖鸡米饭吧！汤汁拌饭，一口一碗
```

## 安装

在 AstrBot WebUI 的「插件管理 → 安装插件」里粘贴仓库地址安装：

```
https://github.com/cloneselfish-wq/astrbot_plugin_find_mom
```

装好后在「插件配置」里填好自己的群号即可，默认三个功能都是开着的。依赖只有 AstrBot 自带的 `aiohttp`，缩略图功能需要 `Pillow`（没装会自动关掉缩略图，不影响抽签）。

## 找妈妈

群里直接发 `找妈妈`（不用 `/`），抽一位 BanG Dream 女声优当今天的妈妈。

- **不带前缀**：走 `GROUP_MESSAGE` 钩子而不是 command，发裸文本就能触发。
- **防误触**：去掉 @、标点、空白后，「找妈妈」必须占据整句（`max_residual=1`）。
  - ✅ `找妈妈` / `找妈妈！` / `找妈妈啊` / `@沙绫 找妈妈`
  - ❌ `找妈妈去了` / `你今天找妈妈了吗` / `妈妈`
- **只回一条**：命中后直接 `send()` + `stop_event()`，避免其他聊天插件对同一条消息再回一句。
- **不重复刷同一个人**：抽签会避开该用户最近 `recent_avoid` 次抽到过的声优。
- **次数用完**：回一句提示，不消耗额度。

妈妈池默认 51 人（11 个组合）+ 2 位彩蛋，见 `moms.json`：

```json
[{"band": "Poppin'Party", "va": "寺川爱美", "role": "户山香澄"}]
```

`va` 是「妈妈」的名字，`band` 是乐队，`role` 是饰演角色。想换成别的企划，把这份 JSON 换成自己的即可（或用 `pool_file` 指向外部文件）。

## 妈妈统计

发 `妈妈统计`（或 `我的妈妈统计` / `妈妈数量`），查自己累计抽到过多少位**不同**的妈妈：

```
冷鸡腿，迄今为止你总共找了15位妈妈了哦
Poppin'Party 4位
Roselia 3位
Morfonica 2位
...
你找到次数最多的妈妈是寺川爱美，累计7次，好好珍惜喔~
隐藏妈妈：找到2次
```

规则：

- **按 QQ 聚合，不分群**：在任何启用的群里抽到的都合并计算。
- **只算「不同」的人**：同一位重复抽到只算 1 位，但内部仍累计次数（用于「次数最多」和隐藏妈妈的次数）。
- **不消耗抽签次数**，也不影响 `quota.json`。
- **不出现声优名**：只按乐队报人数。
- **隐藏妈妈那一行**：一次都没抽到过就整行不显示；抽到过则报**累计次数**（彩蛋可以重复抽，报位数没意义）。
- **全收集祝贺**：池子里每一位都抽到过之后，结尾自动追加一句「🎉 恭喜你已经找到了全部妈妈！」。
- 排序：人数降序，同人数按乐队名字典序。
- 数据落 `stats.json`，**跨天不清零**（`quota.json` 会跨天重置，两者互不影响）。

历史记录可以用 `tools/backfill_stats.py` 从容器日志回填（日志里 `sender=` 是真实 QQ，比聊天记录可靠）：

```bash
docker logs -t astrbot 2>&1 | python3 tools/backfill_stats.py > stats.json
```

## 彩蛋（隐藏妈妈）

`moms.json` 里带 `"egg": true` 的条目不进普通抽签池，**只能靠 `egg_chance` 概率单独命中**：

```json
{"band": "Liella!（Love Live! Superstar!!）", "va": "Liyuu", "role": "唐可可", "egg": true}
```

- **两级判定**：先按 `egg_chance` 判定这次是不是彩蛋，命中后再在彩蛋池里等概率抽一个人。所以 `egg_chance` 是**总概率**，加彩蛋不会抬高总概率，只会把额度在彩蛋之间平分。
- **彩蛋之间会轮换**：只在「上一个彩蛋」之外挑，不会连续两次出同一个人。
- **不扣普通次数**，但计入 `egg_used`，每天最多 `egg_daily_max` 次（整个彩蛋池共享上限）。
- 次数已用完时不再触发彩蛋。
- 彩蛋也走 `{image}` 配图，图缺失自动退回纯文字。

概率：设彩蛋总概率 `c`、普通人数 `n`，则抽到某一位声优的概率是 `(1 - c) / n`。想让彩蛋比任何人都稀有，需要 `c < 1 / (n + 1)`。

### 彩蛋联动点歌

彩蛋条目可以带 `song`（歌名），抽中后自动调 [`astrbot_plugin_music`](https://github.com/AstrBotDevs/AstrBot) 点这首歌：

```json
{
  "band": "Liella!（Love Live! Superstar!!）",
  "va": "Liyuu",
  "role": "唐可可",
  "egg": true,
  "song": "倔强游戏",
  "egg_template": "🎉 彩蛋！{nickname} 抽到了隐藏款——{mom}！（来自：{band}，饰演角色：{role}）\n等等，抽到可可怎么能没有歌——《{song}》给你安排上了 ↓\n这次的缘分不扣次数哦~ 今日剩余次数：{remain}次"
}
```

`egg_template` 是条目级覆盖，写了就用这条（多一个 `{song}` 占位符），没写回退到全局模板。点歌插件没装、搜不到、超时都只打日志，彩蛋消息照发。

## 吃什么

发 `吃什么`（或「吃什么呀」）随机抽一道外卖，带图 + 一句推荐语。菜单和标签体系参考了
[astrbot_plugin_eatdrink](https://github.com/Newbie-L/astrbot_plugin_eatdrink)（AGPL-3.0）。

- 菜单在 `foods.json`，共 **364 道**：356 道正餐（eatdrink 食物库 331 道 + 自带外卖品牌菜）+ 8 道大餐。
  每道菜带 `tags` 分类标签（主食 / 一人食 / 川菜 / 烧烤 / 早餐 / 清淡 / 汤品……共 69 个）。
- **按分类/菜名定向抽**：`吃什么 烧烤`、`吃什么 川菜`、`吃什么 清淡`、`吃什么 海底捞`。
  匹配顺序：标签完全一致 → 标签模糊包含 → 菜名包含；都没有时回一句提示（不改随机抽）。
- **时段策略**（`eat_meal_slot_enable`，默认开）：05:00–09:59 随机抽优先「早餐」类；
  22:00–04:59 优先「清淡 / 汤品」并在句尾加一句深夜提醒。按关键词点抽不受时段影响。
- **大餐**（`kind: egg`，火锅 / 海底捞 / 必胜客 / 自助烤肉这类「出门吃的大餐」）：
  平时就在随机池里按自然比例出现（8 / 364 ≈ 2.2%），也可以用 `吃什么 大餐` 点名；
  抽中走大餐模板（`eat_egg_template`），且不消耗普通次数。
- 图放在 `plugin_data/astrbot_plugin_find_mom/food_images/`，文件名 = 菜名，如 `黄焖鸡米饭.jpg`；缺图自动退纯文字。
- 次数默认不限（`eat_daily_limit: 0`），独立计数，不吃找妈妈的额度。

```json
[
  {"name": "黄焖鸡米饭", "kind": "normal", "desc": "汤汁拌饭，一口一碗", "tags": ["快餐", "主食", "肉食", "家常菜", "一人食"]},
  {"name": "火锅", "kind": "egg", "line": "今天适合加大餐，鸳鸯锅先点上，毛肚七上八下", "tags": ["大餐"]}
]
```

## 抽二次元老婆

发 `抽二次元老婆` 从远程图库抽一位老婆（图库约 2700 张，含 BanG Dream 彩蛋通道）。

统计指令 `二次元老婆统计` 输出：

```
📊 你已抽到 50 位老婆，累计 52 次
IP 榜：《东方Project》3 位 · 《Fate》2 位 · 《Vtuber》2 位 · 《从零开始的异世界生活》2 位 · 《崩坏系列》2 位
最常抽到：冬川花璃《童话般的你开始了恋爱猛攻》× 2 次
邦邦：《BanG Dream》0 位
```

| 行 | 含义 |
|---|---|
| 第一行 | 不同老婆数（同一角色重复抽只算一位）、累计抽中次数 |
| IP 榜 | 按**不同角色数**降序，同数看抽中次数；默认取前 5 |
| 最常抽到 | 个人历史里抽中次数最多的那一位；全是 1 次时显示「还没有重复抽到过」 |
| 邦邦 | `stats_work` 指定的作品（默认 BanG Dream），**固定单列、不参与 IP 榜排名**，0 位也显示 |

> **抽卡回复本身不带统计**（`wife_stats_inline` 默认为 `false`），统计只在发指令时返回。想让它附在抽卡回复里，把这一项打开即可。

「抽二次元老婆」是从原独立插件 `astrbot_plugin_animewife_cn` 并入的，代码在 `wife.py`，配置项统一用 `wife_` 前缀挂在本插件下。

## 配图

1. 把图片放进 `data/plugin_data/astrbot_plugin_find_mom/images/`。
2. 文件名用声优名：`寺川爱美.jpg`、`大桥彩香.png`；支持 png/jpg/jpeg/webp/gif。
3. 配置里 `image_enable=true`，重载插件。
4. 模板里写 `{image}` 可指定图片位置，不写则默认放最前面。**找不到图自动退回纯文字**，不会报错。

也可以在 `<images>/<声优名>/` 子目录里放多张，每次随机取一张；扁平目录放 `<声优名>.jpg` 也行。

## 主要配置项

在 WebUI「插件配置」里改，或直接改 `data/config/astrbot_plugin_find_mom_config.json`（改完重载插件）。

### 找妈妈

| 键 | 默认 | 说明 |
|---|---|---|
| `enable` | true | 总开关 |
| `enabled_groups` | `[]` | 群白名单，留空 = 所有群 |
| `enabled_bot_ids` | `[]` | bot QQ 白名单，留空 = 所有 bot |
| `triggers` | `["找妈妈"]` | 触发词，可加「找妈咪」等 |
| `max_residual` | 1 | 触发词外允许的残留字数，0 = 必须完全一致 |
| `daily_limit` | 3 | 每人每天次数，`<=0` 表示不限制 |
| `recent_avoid` | 5 | 避开最近 N 次抽到的人 |
| `reply_template` | 见上 | 占位符：`{nickname} {mom} {band} {role} {remain} {limit} {qq} {image}` |
| `no_quota_template` | — | 次数用完的回复，占位符 `{nickname} {limit} {used}` |
| `image_enable` / `image_dir` | true / plugin_data 下 images | 配图开关与图包目录 |
| `pool_file` | 空 | 自定义妈妈池 JSON 路径，留空用插件自带 `moms.json` |
| `ignore_bot_qq` | `[]` | 忽略这些 QQ 的触发词（防别的 bot 复读互相触发） |
| `egg_chance` | 0.002 | 彩蛋**总**命中概率，0 = 关闭 |
| `egg_daily_max` | 1 | 每人每天最多触发几次彩蛋，0 = 关闭；彩蛋不消耗普通次数 |

### 妈妈统计

| 键 | 默认 | 说明 |
|---|---|---|
| `stats_enable` | true | 是否启用「妈妈统计」指令 |
| `stats_triggers` | `["妈妈统计","我的妈妈统计","妈妈数量"]` | 统计指令触发词 |
| `stats_header` | 见 schema | 首行，占位符 `{nickname} {total} {qq}` |
| `stats_line` | `{band} {count}位` | 每个乐队一行 |
| `stats_egg` | `隐藏妈妈：找到{count}次` | 隐藏妈妈一行，`{count}`/`{times}` 是累计次数，`{which}` 是位数；没抽到过整行不显示 |
| `stats_show_egg` | true | 是否允许出现这一行（关掉后即使抽到过也不显示） |
| `stats_top` | 见 schema | 次数最多的那位，占位符 `{top} {count}` |
| `stats_all_done` | `🎉 恭喜你已经找到了全部妈妈！` | 全收集时结尾追加的一句，留空不显示 |

### 吃什么

| 键 | 默认 | 说明 |
|---|---|---|
| `eat_enable` | true | 开关 |
| `eat_triggers` | `["吃什么"]` | 触发词，残留 1 字可触发；后面可跟分类/菜名（`吃什么 烧烤`） |
| `eat_enabled_groups` | `[]` | 群白名单，**与找妈妈各自独立** |
| `eat_daily_limit` | 0 | 0 = 不限次 |
| `eat_meal_slot_enable` | true | 时段策略：早餐 / 深夜按分类偏好抽 |
| `eat_late_reminder` | 见 schema | 深夜时段追加的提醒语 |
| `eat_nomatch_template` | 见 schema | 关键词匹配不到时的提示 |
| `eat_egg_chance` | 0.0 | 已停用（旧版彩蛋概率，保留兼容） |
| `eat_egg_daily_max` | 0 | 已停用（旧版彩蛋每日上限） |
| `eat_image_dir` | plugin_data 下 food_images | 菜品图目录 |

### 抽二次元老婆

配置项统一 `wife_` 前缀，详见插件配置页。常用几项：`wife_enable`、`wife_enabled_groups`、`wife_daily_limit`、`wife_triggers`、`wife_stats_triggers`、`wife_stats_inline`（默认 `false`）、`wife_stats_inline_top`（默认 5）。

## 数据文件

| 内容 | 路径 |
|---|---|
| 次数状态 | `data/plugin_data/astrbot_plugin_find_mom/quota.json` |
| 妈妈统计 | `data/plugin_data/astrbot_plugin_find_mom/stats.json` |
| 吃什么次数 | `data/plugin_data/astrbot_plugin_find_mom/eat_state.json` |
| 老婆次数 / 统计 | `data/plugin_data/astrbot_plugin_find_mom/wife/quota.json`、`wife/stats.json` |
| 声优配图 | `data/plugin_data/astrbot_plugin_find_mom/images/<声优名>.jpg` |
| 菜品配图 | `data/plugin_data/astrbot_plugin_find_mom/food_images/<菜名>.jpg` |

全部落在 `data/plugin_data/` 下，更新或重装插件不会丢。

## 常见问题

- **发了没反应**：依次检查 ① 消息有没有被 AstrBot 收到；② `enabled_groups` / `enabled_bot_ids` 是否包含当前群与当前 bot；③ 触发词纯度（`max_residual` 太严可以调大）；④ `enable` 是否被关掉。
- **配图没出来**：确认图片文件名和声优名完全一致（包括空格、全半角），以及 `image_enable` 为 true。缺图只会退成纯文字，不会报错。
- **三个 bot 共用一个 AstrBot 时重复回复**：给每个功能填 `enabled_bot_ids`，或者在 `ignore_bot_qq` 里把其它 bot 加进去。

## 开源说明

本插件按 **AGPL-3.0** 发布，与 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 本体保持一致。

- 「找妈妈」玩法的原始灵感来自群里的第三方 bot「爱音 anon 一号机」，本插件是独立重新实现，没有使用其代码。
- 「吃什么」的菜单（331 道食物及其中文分类标签）、分类定向抽与时段策略参考了 [astrbot_plugin_eatdrink](https://github.com/Newbie-L/astrbot_plugin_eatdrink)（AGPL-3.0，作者 Cybercat）；定向抽、时段偏好、大餐规则按本插件结构重写，未直接引入其代码。菜品照片来自公开网络（仅作展示，版权归原作者），可用自己的图覆盖 `food_images/`。
- 「抽二次元老婆」为原创实现，由本仓库作者早先的独立插件 `astrbot_plugin_animewife_cn` 并入。

欢迎提 Issue / PR。
