"""二次元老婆抽卡（find_mom 内置子模块）

本文件由 `astrbot_plugin_animewife_cn/main.py` 整体并入 `astrbot_plugin_find_mom`，
不再作为独立 Star 注册，而是由 `FindMomPlugin.on_group_message` 调用
`WifeFeature.try_handle(event)`：

- 配置读宿主插件的 `wife_*` 前缀项（`wife_enable` / `wife_triggers` / ...），
  宿主构造时把前缀剥掉传进来，所以下面读到的 key 仍是原插件的名字。
- 数据目录默认是 `plugin_data/astrbot_plugin_find_mom/wife/`（可注入覆盖）。
- 原来的 `@filter.event_message_type(GROUP_MESSAGE, priority=8000)` 入口改成
  `try_handle()`，返回 True 表示「这条我处理了」，宿主直接 return 不再往下走。

原始改造说明（保留）：

基于 monbed/astrbot_plugin_animewifex v1.7.6 改造，与原版的差异：

1. **移除全部 NTR / 交换玩法**：只保留「抽」和「查」。原版的 牛老婆 / 重置牛 /
   切换ntr / 交换老婆 / 同意交换 / 拒绝交换 / 查看交换请求 / 换老婆 / 重置换
   全部不注册，不存在于命令表里，发也不会被响应。
2. **增加生效范围闸门**：原版走 on_all_messages 且无 enable、无群白名单，
   装上去会在所有群响应。这里加 enable / enabled_groups / enabled_bot_ids，
   和 astrbot_plugin_find_mom 同一套语义。
3. **每日次数可配**（默认 3），按「群 + QQ」独立计数、北京时间跨日重置。
   彩蛋不消耗普通次数（egg_free）。
4. **指定作品的角色作为彩蛋**：用加权抽取实现，彩蛋单个角色的权重 = 普通角色的
   egg_weight 倍（默认 0.5，即「概率是其他的一半」），不是两级判定。
5. **触发词改为「抽二次元老婆」**：避免和群里其他 bot 的群友老婆插件（关键词
   「抽老婆」）撞车。因为匹配用 startswith，发「抽老婆」不会命中本插件。
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp

try:  # 缩略图依赖，AstrBot 镜像自带 Pillow；缺失时退化为原始下载
    from PIL import Image as PILImage

    _HAS_PIL = True
except Exception:  # pragma: no cover
    PILImage = None  # type: ignore[assignment]
    _HAS_PIL = False

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import At, Image, Plain
from astrbot.api.star import StarTools

PLUGIN_NAME = "astrbot_plugin_animewife_cn"  # 仅作老数据目录名兜底
WIFE_VERSION = "v1.4.1"

DEFAULT_TZ = "Asia/Shanghai"
DEFAULT_LIST_URL = "https://animewife.dpdns.org/list.txt"
DEFAULT_IMG_BASE = "https://cdn.jsdmirror.com/gh/monbed/wife@main"

# 多镜像轮询：图库 CDN（EdgeOne）间歇性 403 / 大文件限速，
# 单域名重试往往还是同一个坏节点，换域名才有效。
IMAGE_MIRRORS = [
    "https://cdn.jsdmirror.com/gh/monbed/wife@main",
    "https://cdn.jsdelivr.net/gh/monbed/wife@main",
    "https://gcore.jsdelivr.net/gh/monbed/wife@main",
]

# 图库原图未经压缩，单张 1~5MB（实测最大 4.9MB）。直发原图时
# 下载 + base64 上传两步都要几秒到几十秒，所以统一压成本地缩略图再发。
DEFAULT_THUMB_EDGE = 1280
DEFAULT_THUMB_QUALITY = 80
THUMB_MIN_BYTES = 60_000  # 小于这个体积的图没必要压

# 图库清单缓存有效期（秒）
POOL_TTL = 3600

DEFAULT_REPLY_TPL = (
    "{nickname}，你今天的老婆是来自《{source}》的{chara}，请好好珍惜哦~\n"
    "今日剩余次数：{remain}次"
)

DEFAULT_EGG_TPL = (
    "✨ 邦邦彩蛋！{nickname}，你今天的老婆是来自《{source}》的{chara}！\n"
    "{band_hint}这可是要一起开演唱会的缘分，请好好珍惜哦~\n"
    "今日剩余次数：{remain}次（本次不扣次数）"
)

DEFAULT_NO_QUOTA_TPL = (
    "{nickname}，今天的 {limit} 次已经用完啦，明天再来抽二次元老婆哦~"
)

DEFAULT_SEARCH_EMPTY = "没有发现老婆的踪迹，发「抽二次元老婆」抽一个试试吧~"

DEFAULT_SEARCH_TPL = "{owner}的老婆是来自《{source}》的{chara}，羡慕吗？"

# ---- 老婆统计 ----
DEFAULT_STATS_HEADER = "{nickname}，迄今为止你总共找了{total}位不同的老婆了哦"
DEFAULT_STATS_EXTRA = "其中属于《{work}》的有{count}位"
DEFAULT_STATS_EMPTY = "{nickname}，你还没有抽到过老婆哦，发「{trigger}」试试吧~"

# 抽卡回复下面自动附的统计块。邦邦（彩蛋作品）固定单列，不参与 IP 榜排名。
DEFAULT_STATS_INLINE_TPL = (
    "📊 你已抽到 {total} 位老婆，累计 {draws} 次\n"
    "IP 榜：{ip_line}\n"
    "最常抽到：{top_wife}\n"
    "邦邦：{band_label}{band_count} 位"
)

# 图库作品名只有 "BanG Dream"，没有乐队信息；这里按角色名补上，用于彩蛋播报。
# 找不到的角色（如「薇欧拉」）只是不报乐队，不影响抽取。
BAND_OF: dict[str, str] = {
    "户山香澄": "Poppin'Party",
    "花园多惠": "Poppin'Party",
    "牛込里美": "Poppin'Party",
    "山吹沙绫": "Poppin'Party",
    "市谷有咲": "Poppin'Party",
    "凑友希那": "Roselia",
    "冰川纱夜": "Roselia",
    "今井莉莎": "Roselia",
    "宇多川亚子": "Roselia",
    "宇田川亚子": "Roselia",
    "白金燐子": "Roselia",
    "美竹兰": "Afterglow",
    "青叶摩卡": "Afterglow",
    "上原绯玛丽": "Afterglow",
    "宇田川巴": "Afterglow",
    "羽泽鸫": "Afterglow",
    "丸山彩": "Pastel*Palettes",
    "冰川日菜": "Pastel*Palettes",
    "白鹭千圣": "Pastel*Palettes",
    "大和麻弥": "Pastel*Palettes",
    "若宫伊芙": "Pastel*Palettes",
    "弦卷心": "Hello, Happy World!",
    "濑田薰": "Hello, Happy World!",
    "北泽育美": "Hello, Happy World!",
    "松原花音": "Hello, Happy World!",
    "奥泽美咲": "Hello, Happy World!",
    "仓田真白": "Morfonica",
    "桐谷透子": "Morfonica",
    "广町七深": "Morfonica",
    "二叶筑紫": "Morfonica",
    "八潮瑠唯": "Morfonica",
    "和奏瑞依": "RAISE A SUILEN",
    "朝日六花": "RAISE A SUILEN",
    "佐藤益木": "RAISE A SUILEN",
    "鳰原令王那": "RAISE A SUILEN",
    "珠手知由": "RAISE A SUILEN",
    "高松灯": "MyGO!!!!!",
    "千早爱音": "MyGO!!!!!",
    "要乐奈": "MyGO!!!!!",
    "长崎爽世": "MyGO!!!!!",
    "椎名立希": "MyGO!!!!!",
    "丰川祥子": "Ave Mujica",
    "若叶睦": "Ave Mujica",
    "三角初音": "Ave Mujica",
    "三角初华": "Ave Mujica",
    "八幡海铃": "Ave Mujica",
    "祐天寺若麦": "Ave Mujica",
}

_NON_WORD = re.compile(r"[^\u4e00-\u9fa5A-Za-z0-9]+")
_ALNUM = re.compile(r"[^0-9a-z]+")


# ==================== 工具函数 ====================


def get_today(tz: ZoneInfo) -> str:
    """指定时区的当前日期字符串"""
    return datetime.now(tz).date().isoformat()


def _pure(text: str) -> str:
    """只保留中文/字母/数字，用于触发词纯度判断。"""
    return _NON_WORD.sub("", text or "")


def _norm_work(name: str | None) -> str:
    """作品名归一化：去掉空格、标点、感叹号，只留小写字母数字。

    注意：这个版本会把中文整段丢掉，只适合图库里的英文作品名（如 BanG Dream）。
    需要保留中文的场景（统计自定义作品）请用 _norm_work_loose。
    """
    return _ALNUM.sub("", (name or "").lower())


def _norm_work_loose(name: str | None) -> str:
    """作品名宽松归一化：保留中文，去掉空白与标点。"""
    return _NON_WORD.sub("", (name or "").lower())


def _render(template: str, values: dict[str, Any]) -> str:
    """安全渲染：只用 str.replace，模板里多余的花括号不会炸。"""
    out = template or ""
    for key, val in values.items():
        out = out.replace("{" + key + "}", str(val))
    return out


def split_img(img: str) -> tuple[str, str | None]:
    """从图片标识解析出 (角色名, 作品来源)。格式：目录/作品!角色.ext"""
    name = os.path.splitext(img)[0].split("/")[-1]
    if "!" in name:
        source, chara = name.split("!", 1)
        return chara.strip(), source.strip()
    return name.strip(), None


def _looks_like_image(data: bytes) -> bool:
    """按文件头判断是不是真图片。

    必须按内容判断而不是 HTTP 状态码：图库 CDN（腾讯 EdgeOne 节点）对同一张图
    会间歇性返回 403，但 body 里其实是完整的 JPEG 数据，只看状态码会误判成失败。

    另外图库里有扩展名写 .jpg、内容其实是 AVIF 的条目（如「二阶堂希罗」），
    所以最后留一层 Pillow 兜底，认不出的格式只要 Pillow 能打开就算图。
    """
    if len(data) < 5000:
        return False
    if data[:2] == b"\xff\xd8":  # JPEG
        return True
    if data[:4] == b"\x89PNG":  # PNG
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":  # WebP
        return True
    if data[:6] in (b"GIF87a", b"GIF89a"):  # GIF
        return True
    if data[4:12] in (  # AVIF / HEIF 系列
        b"ftypavif",
        b"ftypavis",
        b"ftypmif1",
        b"ftypheic",
        b"ftypheix",
    ):
        return True
    if _HAS_PIL:
        try:
            with PILImage.open(io.BytesIO(data)) as im:
                im.verify()
            return True
        except Exception:
            return False
    return False


# ==================== 插件主体 ====================


class WifeFeature:
    """二次元老婆抽卡（作为 find_mom 的子功能，不继承 Star）。"""

    def __init__(
        self,
        context,
        config: dict,
        data_dir: str | None = None,
        tag: str = "[find_mom/wife]",
    ):
        self.context = context
        self.config = config
        self.tag = tag
        self.data_dir_override = data_dir
        self._init_config()
        self._init_storage()

        # 池子缓存（懒加载）
        self._pool_items: list[str] = []
        self._pool_weights: list[float] = []
        self._pool_loaded_at = 0.0
        self._pool_lock = asyncio.Lock()

        self._state: dict[str, dict[str, Any]] = {}
        self._state_lock = asyncio.Lock()
        self._load_state()
        self._migrate_scope()

        # 统计（跨天累积，与每日次数分离）
        self.stats: dict[str, dict[str, Any]] = {}
        self._load_stats()

        # 后台预热池子，避免第一次抽签等网络
        coro = self.warmup()
        try:
            self._warmup_task = asyncio.create_task(coro)
        except RuntimeError:
            coro.close()
            self._warmup_task = None

        # 后台预热缩略图（不阻塞任何抽签，抽中时命中就直接本地秒发）
        self._prefetch_task: asyncio.Task | None = None
        self._prefetch_stop = False
        if self.prefetch_enable:
            try:
                self._prefetch_task = asyncio.create_task(self._prefetch_loop())
            except RuntimeError:
                self._prefetch_task = None

        logger.info(
            f"{self.tag} 已加载 {WIFE_VERSION}：触发词={self.triggers}，"
            f"每日{self.daily_limit if self.daily_limit > 0 else '不限'}次，"
            f"彩蛋作品={self.egg_works}（权重 {self.egg_weight}），"
            f"群={sorted(self.enabled_groups) or '不限'}，"
            f"bot={sorted(self.enabled_bot_ids) or '不限'}，"
            f"缩略图={'开' if self.thumb_enable else '关'}"
            f"（长边{self.thumb_max_edge} q{self.thumb_quality}），"
            f"预热={'开' if self.prefetch_enable else '关'}，"
            f"统计={'开(' + '/'.join(self.stats_triggers) + ')' if self.stats_enable else '关'}"
            f"/已记录 {len(self.stats)} 人，"
            f"数据目录={self.data_dir}"
        )

    # ---------- 配置 ----------

    def _init_config(self) -> None:
        cfg = self.config

        self.enable = bool(cfg.get("enable", True))
        self.enabled_groups = {
            str(g).strip() for g in (cfg.get("enabled_groups") or []) if str(g).strip()
        }
        self.enabled_bot_ids = {
            str(b).strip() for b in (cfg.get("enabled_bot_ids") or []) if str(b).strip()
        }
        self.ignore_bot_qq = {
            str(q).strip() for q in (cfg.get("ignore_bot_qq") or []) if str(q).strip()
        }

        self.triggers = [
            str(t).strip() for t in (cfg.get("triggers") or ["抽二次元老婆"]) if str(t).strip()
        ]
        self.search_enable = bool(cfg.get("search_enable", True))
        self.search_triggers = [
            str(t).strip()
            for t in (cfg.get("search_triggers") or ["查二次元老婆"])
            if str(t).strip()
        ]
        self.max_residual = max(0, int(cfg.get("max_residual", 1)))

        self.daily_limit = int(cfg.get("daily_limit", 3))
        # 次数限制的粒度：user = 只按 QQ（跨群共用额度），group = 按「群 + QQ」
        self.limit_scope = str(cfg.get("limit_scope") or "user").strip().lower()
        if self.limit_scope not in ("user", "group"):
            self.limit_scope = "user"
        self.egg_works = [
            str(w).strip() for w in (cfg.get("egg_works") or ["BanG Dream"]) if str(w).strip()
        ]
        self.egg_weight = float(cfg.get("egg_weight", 0.5))
        self.egg_free = bool(cfg.get("egg_free", True))

        self.reply_template = str(cfg.get("reply_template") or DEFAULT_REPLY_TPL)
        self.egg_template = str(cfg.get("egg_template") or DEFAULT_EGG_TPL)
        self.no_quota_template = str(
            cfg.get("no_quota_template") or DEFAULT_NO_QUOTA_TPL
        )
        self.search_template = str(cfg.get("search_template") or DEFAULT_SEARCH_TPL)
        self.search_empty = str(cfg.get("search_empty") or DEFAULT_SEARCH_EMPTY)

        # ---- 老婆统计 ----
        self.stats_enable = bool(cfg.get("stats_enable", True))
        self.stats_triggers = [
            str(t).strip()
            for t in (cfg.get("stats_triggers") or ["二次元老婆统计"])
            if str(t).strip()
        ]
        self.stats_header = str(cfg.get("stats_header") or DEFAULT_STATS_HEADER)
        _raw_extra = cfg.get("stats_extra")
        self.stats_extra = DEFAULT_STATS_EXTRA if _raw_extra is None else str(_raw_extra)
        self.stats_empty = str(cfg.get("stats_empty") or DEFAULT_STATS_EMPTY)
        # 统计里单独列出的作品，默认跟彩蛋作品一致（BanG Dream）
        _work = str(cfg.get("stats_work") or "").strip()
        self.stats_work = _work or (self.egg_works[0] if self.egg_works else "")
        self.stats_work_key = _norm_work_loose(self.stats_work)
        # 抽卡回复里附带的统计块（IP 榜 + 抽得最多的那位 + 邦邦固定行）
        # 默认关闭：抽卡回复只发正文，统计只在「二次元老婆统计」指令里返回
        self.stats_inline = bool(cfg.get("stats_inline", False))
        self.stats_inline_top = int(cfg.get("stats_inline_top") or 5)
        self.stats_inline_tpl = str(
            cfg.get("stats_inline_tpl") or DEFAULT_STATS_INLINE_TPL
        )

        self.image_base_url = (
            str(cfg.get("image_base_url") or DEFAULT_IMG_BASE).rstrip("/") + "/"
        )
        self.image_list_url = str(cfg.get("image_list_url") or DEFAULT_LIST_URL)
        self.pool_file = str(cfg.get("pool_file") or "").strip()
        self.log_hits = bool(cfg.get("log_hits", True))

        # ---- 缩略图 / 预热 ----
        self.thumb_enable = bool(cfg.get("thumb_enable", True)) and _HAS_PIL
        self.thumb_max_edge = max(320, int(cfg.get("thumb_max_edge", DEFAULT_THUMB_EDGE)))
        self.thumb_quality = min(
            95, max(50, int(cfg.get("thumb_quality", DEFAULT_THUMB_QUALITY)))
        )
        self.prefetch_enable = bool(cfg.get("prefetch_enable", True))
        self.prefetch_concurrency = max(
            1, min(16, int(cfg.get("prefetch_concurrency", 6)))
        )
        # 自定义镜像优先，内置镜像作为兜底
        custom = [
            str(u).strip().rstrip("/")
            for u in (cfg.get("image_mirrors") or [])
            if str(u).strip()
        ]
        self.image_mirrors = custom or list(IMAGE_MIRRORS)
        if self.image_base_url.rstrip("/") not in self.image_mirrors:
            self.image_mirrors.insert(0, self.image_base_url.rstrip("/"))

        self.tz = self._resolve_timezone()
        self._egg_keys = {_norm_work(w) for w in self.egg_works if _norm_work(w)}

    def _resolve_timezone(self) -> Any:
        """优先用 AstrBot 全局时区，取不到就回退北京时间。

        某些环境没装 tzdata 时 ZoneInfo 会抛 ZoneInfoNotFoundError，
        这里兜底成固定 UTC+8，保证插件不会因为时区而加载失败。
        """
        candidates: list[str] = []
        try:
            tz_name = self.context.get_config().get("timezone")
            if tz_name:
                candidates.append(str(tz_name))
        except Exception:
            pass
        candidates.append(DEFAULT_TZ)

        for name in candidates:
            try:
                return ZoneInfo(name)
            except Exception:
                continue

        logger.error(
            f"{self.tag} 时区 {candidates} 均不可用（可能缺 tzdata），回退固定 UTC+8"
        )
        return timezone(timedelta(hours=8))

    # ---------- 存储 ----------

    def _init_storage(self) -> None:
        if self.data_dir_override:
            data_dir = self.data_dir_override
        else:
            data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        self.data_dir = str(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)

        self.state_file = os.path.join(self.data_dir, "quota.json")
        self.stats_file = os.path.join(self.data_dir, "stats.json")
        self.pool_cache_file = os.path.join(self.data_dir, "wife_list_cache.txt")
        self.img_dir = os.path.join(self.data_dir, "img")
        os.makedirs(self.img_dir, exist_ok=True)
        self.thumb_dir = os.path.join(self.img_dir, "_thumb")
        os.makedirs(self.thumb_dir, exist_ok=True)

    def _load_state(self) -> None:
        if not os.path.exists(self.state_file):
            self._state = {}
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._state = data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as e:
            logger.error(f"{self.tag} 次数状态读取失败，按空状态启动：{e}")
            self._state = {}

    def _save_state(self) -> None:
        tmp = f"{self.state_file}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._state, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_file)
        except Exception as e:
            logger.error(f"{self.tag} 写入次数状态失败：{e}")

    def _quota_key(self, gid: str, qq: str) -> str:
        """次数记录用的键。

        user 模式只按 QQ：同一个人在 A 群抽完 3 次，到 B 群也是 0 次；
        group 模式按「群 + QQ」，每个群各算各的。
        """
        if self.limit_scope == "user":
            return str(qq)
        return f"{gid}:{qq}"

    def _migrate_scope(self) -> None:
        """把历史的「群:QQ」键合并成「QQ」键（仅 user 模式）。

        老版本按「群 + QQ」计数，切换成全局后这些键会被当成陌生用户，
        等于当天额度重置。这里合并一次：同一天用量求和，今日老婆取最新
        那条记录（ts 最大），跨天的直接丢弃（本来跨日就清零）。
        """
        if self.limit_scope != "user":
            return
        old_keys = [k for k in self._state if ":" in str(k)]
        if not old_keys:
            return
        today = get_today(self.tz)
        merged = 0
        for k in old_keys:
            rec = self._state.pop(k, None)
            target = str(k).split(":", 1)[1]
            if not isinstance(rec, dict) or rec.get("date") != today:
                continue
            cur = self._state.get(target)
            if not isinstance(cur, dict) or cur.get("date") != today:
                self._state[target] = rec
            else:
                cur["used"] = int(cur.get("used") or 0) + int(rec.get("used") or 0)
                cur["egg_used"] = int(cur.get("egg_used") or 0) + int(
                    rec.get("egg_used") or 0
                )
                if int(rec.get("ts") or 0) > int(cur.get("ts") or 0):
                    for field in ("img", "chara", "source", "egg", "owner", "ts"):
                        if field in rec:
                            cur[field] = rec[field]
            merged += 1
        self._save_state()
        logger.info(
            f"{self.tag} 次数键已从「群:QQ」迁移为「QQ」：合并 {merged} 条"
            f"（丢弃跨天 {len(old_keys) - merged} 条）"
        )

    # ---------- 统计 ----------

    def _load_stats(self) -> None:
        if not os.path.exists(self.stats_file):
            self.stats = {}
            return
        try:
            with open(self.stats_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.stats = data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as e:
            logger.error(f"{self.tag} 统计读取失败，按空统计启动：{e}")
            self.stats = {}

    def _save_stats(self) -> None:
        tmp = f"{self.stats_file}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.stats, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.stats_file)
        except Exception as e:
            logger.error(f"{self.tag} 写入统计失败：{e}")

    @staticmethod
    def _wife_key(chara: str, source: str) -> str:
        """同一位老婆的唯一键：作品!角色。同名不同作品分开算。"""
        source = (source or "").strip()
        chara = (chara or "").strip()
        return f"{source}!{chara}" if source else chara

    def _record_stat(
        self, qq: str, nick: str, chara: str, source: str, is_egg: bool, when: str
    ) -> None:
        """把一次抽中记进统计。统计跨天累积，永不随每日次数清零。"""
        rec = self.stats.get(qq)
        if not isinstance(rec, dict):
            rec = {"wives": {}, "first_seen": when, "last_seen": when}
            self.stats[qq] = rec
        wives = rec.get("wives")
        if not isinstance(wives, dict):
            wives = rec["wives"] = {}

        key = self._wife_key(chara, source)
        item = wives.get(key)
        if isinstance(item, dict):
            item["cnt"] = int(item.get("cnt") or 0) + 1
            item["last"] = max(str(item.get("last") or when), when)
            if is_egg:
                item["egg"] = True
        else:
            wives[key] = {
                "chara": chara,
                "source": source or "",
                "egg": bool(is_egg),
                "cnt": 1,
                "first": when,
                "last": when,
            }
        if nick and not rec.get("nick"):
            rec["nick"] = nick
        rec["first_seen"] = min(str(rec.get("first_seen") or when), when)
        rec["last_seen"] = max(str(rec.get("last_seen") or when), when)

    def _stats_snapshot(self, qq: str) -> dict[str, Any] | None:
        """把一个人的累计统计压成模板能用的字段。没记录返回 None。

        - ranked：非彩蛋作品，按「不同角色数」降序，同数再看抽中次数，最后看名字
        - 邦邦（stats_work）不进 ranked，固定单列，避免和前五重复
        """
        rec = self.stats.get(qq)
        wives = (rec or {}).get("wives") if isinstance(rec, dict) else None
        if not isinstance(wives, dict) or not wives:
            return None

        src_chars: dict[str, int] = {}
        src_times: dict[str, int] = {}
        draws = 0
        top: tuple[int, str, str] | None = None
        for v in wives.values():
            if not isinstance(v, dict):
                continue
            cnt = int(v.get("cnt") or 1)
            src = str(v.get("source") or "").strip() or "其他"
            src_chars[src] = src_chars.get(src, 0) + 1
            src_times[src] = src_times.get(src, 0) + cnt
            draws += cnt
            if top is None or cnt > top[0]:
                top = (cnt, str(v.get("chara") or ""), src)

        band_count = 0
        band_times = 0
        if self.stats_work_key:
            for s in src_chars:
                if _norm_work_loose(s) == self.stats_work_key:
                    band_count = src_chars[s]
                    band_times = src_times[s]
                    break

        ranked = [
            (s, n)
            for s, n in src_chars.items()
            if not (self.stats_work_key and _norm_work_loose(s) == self.stats_work_key)
        ]
        ranked.sort(key=lambda kv: (-kv[1], -src_times[kv[0]], kv[0]))

        return {
            "total": len(wives),
            "draws": draws,
            "ranked": ranked,
            "ip_count": len(ranked),
            "band_count": band_count,
            "band_times": band_times,
            "top": top,
        }

    def _stats_fields(self, snap: dict[str, Any], nickname: str, qq: str) -> dict[str, Any]:
        """把快照转成模板占位符。"""
        top_n = max(0, self.stats_inline_top)
        parts = [f"《{s}》{n} 位" for s, n in snap["ranked"][:top_n]]
        cnt, chara, src = snap["top"] or (0, "", "")
        if cnt >= 2 and chara:
            top_wife = f"{chara}《{src}》× {cnt} 次"
        else:
            top_wife = "还没有重复抽到过（都是新老婆）"
        band_label = f"《{self.stats_work}》" if self.stats_work else "邦邦"
        return {
            "nickname": nickname,
            "qq": qq,
            "total": snap["total"],
            "draws": snap["draws"],
            "ip_count": snap["ip_count"],
            "ip_line": " · ".join(parts) if parts else "暂无",
            "top_wife": top_wife,
            "top_chara": chara,
            "top_source": src,
            "top_count": cnt,
            "band_label": band_label,
            "band_count": snap["band_count"],
            "band_times": snap["band_times"],
            # 兼容老的 stats_extra 模板占位符 {work} / {count}
            "work": self.stats_work,
            "count": snap["band_count"],
        }

    def _stats_text(self, qq: str, nickname: str) -> str:
        """统计文本：总老婆数 + 指定作品数 + IP 榜 + 抽得最多的那位。"""
        snap = self._stats_snapshot(qq)
        if snap is None:
            return _render(
                self.stats_empty,
                {
                    "nickname": nickname,
                    "qq": qq,
                    "trigger": self.triggers[0] if self.triggers else "抽二次元老婆",
                },
            )

        fields = self._stats_fields(snap, nickname, qq)
        lines = [_render(self.stats_header, fields)]
        if self.stats_extra:
            lines.append(_render(self.stats_extra, fields))
        lines.append(_render("IP 榜：{ip_line}", fields))
        lines.append(_render("最常抽到：{top_wife}", fields))
        return "\n".join(lines)

    def _inline_stats_text(self, qq: str) -> str:
        """抽卡回复后面附的统计块。开关关了或没记录就返回空串。"""
        if not (self.stats_enable and self.stats_inline):
            return ""
        snap = self._stats_snapshot(qq)
        if snap is None:
            return ""
        return _render(self.stats_inline_tpl, self._stats_fields(snap, "", qq))

    def _rec(self, key: str, today: str) -> dict[str, Any]:
        """取今日记录，跨日自动重置。"""
        rec = self._state.get(key)
        if not isinstance(rec, dict) or rec.get("date") != today:
            rec = {"date": today, "used": 0, "egg_used": 0}
            self._state[key] = rec
        return rec

    # ---------- 池子 ----------

    def _read_cache(self, ignore_ttl: bool = False) -> list[str]:
        """读图库清单缓存。ignore_ttl=True 时即使过期也返回（网络失败兜底）。"""
        if not os.path.exists(self.pool_cache_file):
            return []
        if not ignore_ttl and time.time() - os.path.getmtime(self.pool_cache_file) >= POOL_TTL:
            return []
        try:
            with open(self.pool_cache_file, "r", encoding="utf-8") as f:
                return [s for s in (line.strip() for line in f.read().splitlines()) if s]
        except (OSError, UnicodeDecodeError):
            return []

    def _write_cache(self, lines: list[str]) -> None:
        try:
            with open(self.pool_cache_file, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
        except OSError as e:
            logger.error(f"{self.tag} 池子缓存写入失败：{e}")

    async def _fetch_list(self) -> list[str]:
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(self.image_list_url) as resp:
                    if resp.status != 200:
                        logger.error(
                            f"{self.tag} 图库清单 HTTP {resp.status}：{self.image_list_url}"
                        )
                        return []
                    text = await resp.text()
            return [s for s in (line.strip() for line in text.splitlines()) if s]
        except Exception as e:
            logger.error(f"{self.tag} 拉取图库清单失败：{e!r}")
            return []

    def _build_weights(self, lines: list[str]) -> None:
        items: list[str] = []
        weights: list[float] = []
        egg_n = 0
        for img in lines:
            _, source = split_img(img)
            if _norm_work(source) in self._egg_keys:
                items.append(img)
                weights.append(self.egg_weight)
                egg_n += 1
            else:
                items.append(img)
                weights.append(1.0)
        self._pool_items = items
        self._pool_weights = weights
        total = sum(weights) or 1.0
        egg_share = (egg_n * self.egg_weight) / total if total else 0.0
        logger.info(
            f"{self.tag} 池子 {len(items)} 条，其中彩蛋 {egg_n} 条"
            f"（单角色权重 {self.egg_weight}，彩蛋整体占比 {egg_share:.3%}）"
        )

    async def _ensure_pool(self) -> bool:
        async with self._pool_lock:
            if self._pool_items and time.time() - self._pool_loaded_at < POOL_TTL:
                return True

            lines: list[str] = []
            if self.pool_file and os.path.exists(self.pool_file):
                try:
                    with open(self.pool_file, "r", encoding="utf-8") as f:
                        lines = [s for s in (x.strip() for x in f.read().splitlines()) if s]
                except (OSError, UnicodeDecodeError):
                    lines = []

            if not lines:
                lines = self._read_cache()
            if not lines:
                lines = await self._fetch_list()
                if lines:
                    self._write_cache(lines)
            if not lines:
                # 过期缓存兜底，总比不能抽好
                lines = self._read_cache(ignore_ttl=True)
            if not lines:
                return False

            self._build_weights(lines)
            self._pool_loaded_at = time.time()
            return True

    def _is_egg(self, source: str | None) -> bool:
        return bool(_norm_work(source)) and _norm_work(source) in self._egg_keys

    def _draw(self) -> str:
        return random.choices(self._pool_items, weights=self._pool_weights, k=1)[0]

    async def warmup(self) -> None:
        """后台预热池子，失败不影响插件加载。"""
        try:
            ok = await self._ensure_pool()
            if not ok:
                logger.error(f"{self.tag} 启动预热失败：池子为空，抽签会报错")
        except Exception as e:
            logger.error(f"{self.tag} 启动预热异常：{e!r}")

    # ---------- 图片 ----------

    @staticmethod
    def _safe_join(base: str, rel: str) -> str | None:
        """拼路径并防逃逸（rel 来自图库清单，不能直接信）。"""
        try:
            base_abs = os.path.abspath(base)
            path = os.path.abspath(os.path.join(base_abs, rel))
            if os.path.commonpath([base_abs, path]) != base_abs:
                return None
            return path
        except Exception:
            return None

    def _cache_path(self, img: str) -> str | None:
        """落盘缓存路径：缩略图开启时统一转成 .jpg 存在 _thumb 下。"""
        if self.thumb_enable:
            stem = os.path.splitext(img)[0]
            return self._safe_join(self.thumb_dir, stem + ".jpg")
        return self._safe_join(self.img_dir, img)

    def _local_image(self, img: str) -> str | None:
        """可直接发送的本地文件。缩略图模式下只认缩略图。

        注意不能把原图算作「本地可用」——原图 1~5MB，一旦命中就会直接
        发原图，等于绕开压缩，正是慢的根源。原图在这里只作为压缩来源。
        """
        cand = self._cache_path(img)
        if cand and os.path.exists(cand) and os.path.getsize(cand) > 5000:
            return cand
        if not self.thumb_enable:
            p = self._safe_join(self.img_dir, img)
            if p and os.path.exists(p) and os.path.getsize(p) > 5000:
                return p
        return None

    def _shrink_sync(self, data: bytes) -> bytes:
        """把原图压成长边 thumb_max_edge 的 JPEG。失败就返回原数据。"""
        if not self.thumb_enable or len(data) < THUMB_MIN_BYTES:
            return data
        try:
            im = PILImage.open(io.BytesIO(data))
            try:
                from PIL import ImageOps

                im = ImageOps.exif_transpose(im)
            except Exception:
                pass
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                bg = PILImage.new("RGB", im.size, (255, 255, 255))
                bg.paste(im, mask=im.split()[-1])
                im = bg
            elif im.mode != "RGB":
                im = im.convert("RGB")

            w, h = im.size
            edge = max(w, h)
            if edge > self.thumb_max_edge:
                scale = self.thumb_max_edge / float(edge)
                im = im.resize(
                    (max(1, int(w * scale)), max(1, int(h * scale))),
                    PILImage.LANCZOS,
                )
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=self.thumb_quality, optimize=True)
            small = out.getvalue()
            return small if len(small) < len(data) else data
        except Exception as e:
            logger.error(f"{self.tag} 缩略图压缩失败，改用原图：{e!r}")
            return data

    async def _download_image(self, img: str) -> bytes | None:
        """多镜像轮询下载。单域名失败就立刻换域名，不做同域名重试。

        图库 CDN 的 403 是节点级的（换个域名通常就好了），在原域名上
        重试只会把 4 秒的失败拖成 5 秒以上，纯浪费。
        """
        rel = quote(img, safe="/!")
        for base in self.image_mirrors:
            url = f"{base}/{rel}"
            host = base.split("/")[2] if "//" in base else base
            try:
                timeout = aiohttp.ClientTimeout(total=20, sock_connect=6)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(
                        url,
                        headers={
                            "User-Agent": (
                                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                "AppleWebKit/537.36 (KHTML, like Gecko) "
                                "Chrome/126.0 Safari/537.36"
                            ),
                            "Referer": "https://github.com/monbed/wife",
                            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
                        },
                    ) as resp:
                        data = await resp.read()
                        status = resp.status
                if _looks_like_image(data):
                    return data
                logger.warning(
                    f"{self.tag} {host} 返回非图片"
                    f"（HTTP {status} / {len(data)}B）：{img}"
                )
            except Exception as e:
                logger.warning(
                    f"{self.tag} {host} 下载异常：{img} | {e!r}"[:300]
                )
        return None

    async def _resolve_image(self, img: str) -> str | None:
        """确保图片在本地可用，返回可直接发送的本地路径。

        原图单张 1~5MB，直发要「下载 → base64 → 上传」三跳，实测单张
        最慢 82 秒。这里下载后立刻压成长边 1280 的 JPEG（约 100~250KB），
        此后同一角色直接读本地，不再碰网络。
        """
        local = self._local_image(img)
        if local:
            return local

        # 有原图就直接压，不用再下
        origin = self._safe_join(self.img_dir, img)
        if origin and os.path.exists(origin) and os.path.getsize(origin) > 5000:
            try:
                with open(origin, "rb") as f:
                    data = f.read()
                small = await asyncio.to_thread(self._shrink_sync, data)
                path = self._cache_path(img)
                if path:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "wb") as f:
                        f.write(small)
                    if path != origin and len(small) < len(data):
                        try:
                            os.remove(origin)
                        except OSError:
                            pass
                    return path
            except OSError:
                pass

        data = await self._download_image(img)
        if not data:
            logger.error(f"{self.tag} 图片全部镜像下载失败，回退 URL 直发：{img}")
            return None

        small = await asyncio.to_thread(self._shrink_sync, data)
        path = self._cache_path(img)
        if not path:
            return None
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(small)
        except OSError as e:
            logger.error(f"{self.tag} 缩略图写入失败：{e}")
            return None
        return path

    async def _prefetch_loop(self) -> None:
        """后台把整池图抓下来压成缩略图，让后续抽签命中本地。

        启动后只跑一轮；失败的下次启动再补。并发 6，量级是几千张，
        跑完就不再占带宽。
        """
        try:
            await asyncio.sleep(20)  # 避开启动时的插件加载高峰
            if not await self._ensure_pool():
                logger.warning(f"{self.tag} 预热跳过：池子不可用")
                return
            todo = [x for x in list(self._pool_items) if not self._local_image(x)]
            if not todo:
                logger.info(f"{self.tag} 缩略图预热：已全部命中本地")
                return
            logger.info(
                f"{self.tag} 缩略图预热开始：{len(todo)}/{len(self._pool_items)} "
                f"张待抓，并发 {self.prefetch_concurrency}"
            )
            sem = asyncio.Semaphore(self.prefetch_concurrency)
            done = 0
            fail = 0
            started = time.time()

            async def one(name: str) -> bool:
                async with sem:
                    if self._prefetch_stop:
                        return False
                    return bool(await self._resolve_image(name))

            for i in range(0, len(todo), 50):
                if self._prefetch_stop:
                    break
                chunk = todo[i : i + 50]
                results = await asyncio.gather(
                    *(one(x) for x in chunk), return_exceptions=True
                )
                done += sum(1 for r in results if r is True)
                fail += sum(1 for r in results if r is not True)
                logger.info(
                    f"{self.tag} 预热进度 {i + len(chunk)}/{len(todo)}"
                    f"（成功 {done} 失败 {fail}，"
                    f"已耗时 {int(time.time() - started)}s）"
                )
            logger.info(
                f"{self.tag} 缩略图预热结束：成功 {done} 失败 {fail}，"
                f"耗时 {int(time.time() - started)}s"
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"{self.tag} 预热任务异常：{e!r}")

    def _build_image_component(self, img: str):
        try:
            path = self._local_image(img)
            if path:
                return Image.fromFileSystem(path)
            return Image.fromURL(self.image_base_url + quote(img, safe="/!"))
        except Exception:
            return None

    def _build_chain(self, text: str, img: str | None) -> list[Any]:
        chain: list[Any] = []
        comp = self._build_image_component(img) if img else None
        if comp is not None:
            chain.append(comp)
        chain.append(Plain(text))
        return chain

    async def _send_and_stop(self, event: AstrMessageEvent, chain: list[Any]) -> None:
        """直发 + 阻断后续插件，避免 group_chat_plus 对触发词再回一句。"""
        try:
            if chain:
                await event.send(event.chain_result(chain))
        finally:
            event.stop_event()

    # ---------- 触发与范围 ----------

    @staticmethod
    def _plain_text(event: AstrMessageEvent) -> str:
        """只取 Plain 段，丢掉 @ / 图片 / 引用，避免 At 段污染触发词判断。"""
        try:
            messages = event.get_messages() or []
        except Exception:
            return event.get_message_str() or ""
        buf: list[str] = []
        for seg in messages:
            if type(seg).__name__ == "Plain":
                buf.append(str(getattr(seg, "text", "") or ""))
        return "".join(buf)

    def _match_any(self, raw_text: str, triggers: list[str]) -> str | None:
        text = _pure(raw_text)
        if not text:
            return None
        for trig in triggers:
            if text == _pure(trig):
                return trig
        for trig in triggers:
            key = _pure(trig)
            if key and text.startswith(key) and len(text) - len(key) <= self.max_residual:
                return trig
        return None

    def _in_scope(self, event: AstrMessageEvent) -> bool:
        gid = str(event.get_group_id() or "")
        if self.enabled_groups and gid not in self.enabled_groups:
            return False
        if self.enabled_bot_ids:
            try:
                self_id = str(event.get_self_id() or "")
            except Exception:
                self_id = ""
            if self_id not in self.enabled_bot_ids:
                return False
        return True

    def _parse_target(self, event: AstrMessageEvent) -> str | None:
        if not getattr(event, "message_obj", None):
            return None
        try:
            self_id = str(event.get_self_id())
            for comp in event.message_obj.message or []:
                if isinstance(comp, At) and str(comp.qq) != self_id:
                    return str(comp.qq)
        except Exception:
            return None
        return None

    # ---------- 命令 ----------

    async def try_handle(self, event: AstrMessageEvent) -> bool:
        """宿主插件在 on_group_message 里调用：True = 已处理并已 stop_event。"""
        try:
            if not self.enable:
                return False
            if not self._in_scope(event):
                return False

            gid = str(event.get_group_id() or "")
            sender_id = str(event.get_sender_id() or "")
            if not gid or not sender_id:
                return False
            if sender_id in self.ignore_bot_qq:
                return False

            plain = self._plain_text(event)

            if self.stats_enable and self._match_any(plain, self.stats_triggers):
                await self._handle_stats(event, gid, sender_id)
                return True

            if self.search_enable and self._match_any(plain, self.search_triggers):
                await self._handle_search(event, gid, sender_id)
                return True

            if self._match_any(plain, self.triggers):
                await self._handle_draw(event, gid, sender_id)
                return True
            return False
        except Exception:
            logger.exception(f"{self.tag} 处理消息异常")
            return False

    async def _handle_draw(
        self, event: AstrMessageEvent, gid: str, sender_id: str
    ) -> None:
        t0 = time.perf_counter()
        nickname = ""
        try:
            nickname = str(event.get_sender_name() or "").strip()
        except Exception:
            nickname = ""
        if not nickname:
            nickname = sender_id

        today = get_today(self.tz)
        key = self._quota_key(gid, sender_id)

        # 阶段一：配额预检（纯内存，不阻塞）
        async with self._state_lock:
            rec = self._rec(key, today)
            pre_used = int(rec.get("used") or 0)
        if self.daily_limit > 0 and pre_used >= self.daily_limit:
            text = _render(
                self.no_quota_template,
                {
                    "nickname": nickname,
                    "limit": self.daily_limit,
                    "used": pre_used,
                    "qq": sender_id,
                },
            )
            await self._send_and_stop(event, self._build_chain(text, None))
            return

        # 阶段二：确保池子可用（可能走网络，不能持状态锁）
        if not await self._ensure_pool():
            await self._send_and_stop(
                event, self._build_chain("老婆图库加载失败了，请稍后再试~", None)
            )
            return

        # 阶段三：抽签 + 记账（锁内只做内存操作与落盘）
        async with self._state_lock:
            rec = self._rec(key, today)
            used = int(rec.get("used") or 0)
            if self.daily_limit > 0 and used >= self.daily_limit:
                # 同一人并发连发时第二次会走到这里
                text = _render(
                    self.no_quota_template,
                    {
                        "nickname": nickname,
                        "limit": self.daily_limit,
                        "used": used,
                        "qq": sender_id,
                    },
                )
                await self._send_and_stop(event, self._build_chain(text, None))
                return

            img = self._draw()
            chara, source = split_img(img)
            is_egg = self._is_egg(source)

            if not (is_egg and self.egg_free):
                rec["used"] = used + 1
            if is_egg:
                rec["egg_used"] = int(rec.get("egg_used") or 0) + 1

            rec.update(
                {
                    "img": img,
                    "chara": chara,
                    "source": source or "",
                    "egg": is_egg,
                    "owner": nickname,
                    "ts": int(time.time()),
                }
            )
            self._state[key] = rec
            self._record_stat(
                sender_id,
                nickname,
                chara or "",
                source or "",
                is_egg,
                datetime.now(self.tz).strftime("%Y-%m-%d %H:%M"),
            )
            self._save_state()
            self._save_stats()

            used_now = int(rec.get("used") or 0)
            remain = max(0, self.daily_limit - used_now) if self.daily_limit > 0 else -1
            remain_text = "不限" if remain < 0 else str(remain)

        # 阶段四：缓存图片 + 发送（锁外）
        t_img = time.perf_counter()
        local = await self._resolve_image(img)
        t_ready = time.perf_counter()

        band = BAND_OF.get(chara or "", "")
        values = {
            "nickname": nickname,
            "chara": chara or img,
            "source": source or "",
            "band": band,
            "band_hint": f"「{band}」的成员亲自来赴约，" if band else "",
            "remain": remain_text,
            "limit": self.daily_limit,
            "used": used_now,
            "qq": sender_id,
            "total": len(self._pool_items),
        }

        text = _render(self.egg_template if is_egg else self.reply_template, values)
        extra = self._inline_stats_text(sender_id)
        if extra:
            text = f"{text}\n\n{extra}"
        await self._send_and_stop(event, self._build_chain(text, img))

        if self.log_hits:
            tag = "彩蛋" if is_egg else "抽中"
            logger.info(
                f"{self.tag} {tag} group={gid} sender={sender_id} "
                f"chara={chara}（{source or '-'}）band={band or '-'} "
                f"used={used_now}/{self.daily_limit} remain={remain_text} "
                f"img={img} cache={'local' if local else 'remote'} "
                f"耗时 图={t_ready - t_img:.2f}s 发={time.perf_counter() - t_ready:.2f}s "
                f"总={time.perf_counter() - t0:.2f}s"
            )

    async def _handle_search(
        self, event: AstrMessageEvent, gid: str, sender_id: str
    ) -> None:
        target = self._parse_target(event) or sender_id
        today = get_today(self.tz)
        rec = self._state.get(self._quota_key(gid, target))

        if not isinstance(rec, dict) or rec.get("date") != today or not rec.get("img"):
            await self._send_and_stop(event, self._build_chain(self.search_empty, None))
            return

        chara = rec.get("chara") or ""
        source = rec.get("source") or ""
        owner = rec.get("owner") or target
        img = rec.get("img") or ""

        text = _render(
            self.search_template,
            {
                "owner": owner,
                "chara": chara,
                "source": source,
                "band": BAND_OF.get(chara, ""),
                "qq": target,
            },
        )
        await self._resolve_image(img)
        await self._send_and_stop(event, self._build_chain(text, img))

    async def _handle_stats(
        self, event: AstrMessageEvent, gid: str, sender_id: str
    ) -> None:
        """老婆统计：总的不同老婆数，以及指定作品（默认 BanG Dream）的数量。"""
        target = self._parse_target(event) or sender_id
        nickname = ""
        try:
            nickname = str(event.get_sender_name() or "").strip()
        except Exception:
            nickname = ""
        if target != sender_id:
            # 查别人时不拿自己的昵称冒充
            nickname = ""
        rec = self.stats.get(target)
        if isinstance(rec, dict) and rec.get("nick"):
            nickname = str(rec["nick"])
        if not nickname:
            nickname = target

        text = self._stats_text(target, nickname)
        await self._send_and_stop(event, self._build_chain(text, None))

    async def shutdown(self):
        """宿主插件 terminate 时调用，收掉后台任务。"""
        self._prefetch_stop = True
        for attr in ("_warmup_task", "_prefetch_task"):
            try:
                task = getattr(self, attr, None)
                if task and not task.done():
                    task.cancel()
            except Exception:
                pass
