"""
astrbot_plugin_find_mom —— 在群里发「找妈妈」，抽一位 BanG Dream 女声优当今天的妈妈。

玩法灵感来自群聊里流行的「找妈妈」bot：
  群友发「找妈妈」→ 随机抽一位 BanG Dream 女声优，回复声优名 + 所属乐队 + 饰演角色，
  并附带「今日剩余次数」。每人每天默认 3 次。

设计要点：
- **触发不带前缀**：走 `event_message_type(GROUP_MESSAGE)` 而不是 `@filter.command`，
  因为群里发的是裸文本「找妈妈」，没有 wake_prefix。
- **严格限定作用域**：AstrBot 是单进程多平台适配器，插件对所有 bot 都可见。
  所以必须用 `event.get_self_id()` 过滤（可在 enabled_bot_ids 里指定放行哪些 bot）
  + `event.get_group_id()` 群白名单（enabled_groups）。
- **命中后自发送 + stop_event**：避免 group_chat_plus 看到「找妈妈」再回一句，
  导致群里出现两条回复。stop_event() 之后 pipeline 不再进 RespondStage，
  所以必须用 event.send() 直发（不能用 yield）。
- **防误触**：只有去掉 @/标点/空白、且「找妈妈」占据整句（剩余字符数
  <= max_residual，默认 1）才响应。避免「你今天找妈妈了吗」这种闲聊被当成指令。
- **次数按「群 + QQ」独立计数**，自然日（北京时间）重置，状态落盘到
  plugin_data，重启不丢。
- **抽签避开最近 N 次抽到的人**，避免同一个人连续出现。
- **图片可选**：默认关闭。打开后从 image_dir 里按「声优名」找图，找不到就纯文字，
  不会因为缺图而报错。
- **妈妈统计**：发「妈妈统计」查自己抽到过多少位**不同**的妈妈。按 QQ 聚合、跨群合并、
  跨天不清零，数据落 stats.json。回复只按乐队报人数，绝不出现具体声优名。
- **吃什么**：发「吃什么」随机抽一道外卖（老乡鸡、黄焖鸡、螺蛳粉……），带配图；
  发「吃什么 烧烤」「吃什么 川菜」可按分类定向抽（菜单条目标签来自 eatdrink 食物库，
  见 README 致谢）；早餐/深夜时段自动偏向对应分类。大餐（火锅、海底捞这类
  「外卖送不到、必须出门吃」的）平时也在随机池里按自然比例出现，也可以直接
  「吃什么 大餐」点名。它是独立功能：自己的群白名单、自己的次数（默认不限）、
  自己的图目录与菜单文件（foods.json），完全不消耗找妈妈的次数。
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.star.star_tools import StarTools

try:
    from astrbot.api import logger
except ImportError:  # 兼容旧版
    import logging

    logger = logging.getLogger(__name__)

try:  # 抽二次元老婆：原 animewife_cn 插件整体并入本插件，作为子模块
    from .wife import WifeFeature
except Exception:  # 插件目录没有 __init__.py，AstrBot 按文件加载 main.py，相对导入会失败
    import importlib.util as _ilu
    import sys as _sys
    from pathlib import Path as _Path

    def _load_wife_feature():
        mod_name = "astrbot_plugin_find_mom_wife"
        if mod_name in _sys.modules:
            return _sys.modules[mod_name].WifeFeature
        path = _Path(__file__).resolve().parent / "wife.py"
        spec = _ilu.spec_from_file_location(mod_name, path)
        module = _ilu.module_from_spec(spec)
        _sys.modules[mod_name] = module
        spec.loader.exec_module(module)
        return module.WifeFeature

    try:
        WifeFeature = _load_wife_feature()
    except Exception:  # pragma: no cover
        WifeFeature = None  # type: ignore[assignment]
        logger.exception("[find_mom] wife.py 加载失败，抽二次元老婆功能不可用")


PLUGIN_NAME = "astrbot_plugin_find_mom"
IMG_TOKEN = "\x00__FIND_MOM_IMAGE__\x00"
BEIJING = timezone(timedelta(hours=8))
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
# 中文属于 \w，所以这条正则只吃掉标点、空白与 emoji
_NON_WORD = re.compile(r"[\s\W_]+", re.UNICODE)

DEFAULT_REPLY = (
    "{nickname}，你今天的妈妈是{mom}，小宝宝要乖乖听她的话哦~"
    "（来自乐队：{band}，饰演角色：{role}）\n今日剩余次数：{remain}次"
)
DEFAULT_NO_QUOTA = "{nickname}，今天的 {limit} 次已经用完啦，明天再来找妈妈哦~"
DEFAULT_EGG_TPL = (
    "🎉 彩蛋！{nickname} 抽到了隐藏款——{mom}！"
    "（来自：{band}，饰演角色：{role}）\n"
    "这次的缘分不扣次数哦~ 今日剩余次数：{remain}次"
)

# ---- 妈妈统计 ----
DEFAULT_STATS_HEADER = "{nickname}，迄今为止你总共找了{total}位妈妈了哦"
DEFAULT_STATS_LINE = "{band} {count}位"
DEFAULT_STATS_EGG = "隐藏妈妈：找到{count}次"
DEFAULT_STATS_TOP = "你找到次数最多的妈妈是{top}，累计{count}次，好好珍惜喔~"
DEFAULT_STATS_EMPTY = "{nickname}，你还没有找过妈妈哦，发「找妈妈」试试吧~"
DEFAULT_STATS_ALL_DONE = "🎉 恭喜你已经找到了全部妈妈！"

# ---- 吃什么 ----
DEFAULT_EAT_REPLY = "{image}{nickname}，今天就吃{dish}吧！{desc}"
DEFAULT_EAT_EGG = (
    "🎉 彩蛋！{nickname}，{line}\n"
    "{dish} 这种外卖是送不到的，出门去吃吧~"
)
DEFAULT_EAT_NO_QUOTA = "{nickname}，今天的 {limit} 次已经用完啦，明天再想吃啥吧~"
DEFAULT_EAT_NOMATCH = (
    "菜单里没找到和「{keyword}」相关的，换个说法试试？"
    "比如「吃什么 烧烤」「吃什么 川菜」「吃什么 清淡」「吃什么 大餐」。"
)
DEFAULT_EAT_LATE_REMINDER = "温馨提示：夜深啦，少吃一点、清淡一点更健康哦~"
# 「吃什么 <关键词>」后面的关键词最长取多少字（按纯文字算）
_EAT_KW_MAX = 8
# 句尾语气词：跟着「吃什么」时当成闲聊，走随机而不是关键词
_EAT_KW_STOP = {"好呢", "好啊", "好呀", "好的", "什么", "啥", "什么呀", "啥呀", "呢"}


def _pure_text(text: str) -> str:
    """只保留中文/字母/数字。"""
    return _NON_WORD.sub("", text or "")


def _eat_meal_slot(hour: int) -> str:
    """当前小时的用餐时段：breakfast(05-10) / meal(10-22) / late_night(22-05)。"""
    hour = int(hour) % 24
    if 5 <= hour < 10:
        return "breakfast"
    if 22 <= hour or hour < 5:
        return "late_night"
    return "meal"


def _pure(text: str) -> str:
    """只保留中文/字母/数字，用于触发词纯度判断。"""
    return _NON_WORD.sub("", text or "")


def _render(template: str, values: dict[str, Any]) -> str:
    """安全渲染模板：只用 str.replace，用户写多余的花括号也不会炸。"""
    out = template or ""
    for key, val in values.items():
        out = out.replace("{" + key + "}", str(val))
    return out


@register(
    PLUGIN_NAME,
    "草莓",
    "找妈妈 / 吃什么 / 抽二次元老婆 三合一（各自独立开关、群白名单与次数）",
    "v1.5.0",
)
class FindMomPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.data_dir / "quota.json"
        self.stats_file = self.data_dir / "stats.json"

        self.enable = bool(self.config.get("enable", True))
        self.enabled_groups = {
            str(g).strip() for g in (self.config.get("enabled_groups") or []) if str(g).strip()
        }
        self.enabled_bot_ids = {
            str(b).strip() for b in (self.config.get("enabled_bot_ids") or []) if str(b).strip()
        }
        self.triggers = [
            str(t).strip() for t in (self.config.get("triggers") or ["找妈妈"]) if str(t).strip()
        ]
        self.max_residual = int(self.config.get("max_residual", 1))
        self.daily_limit = int(self.config.get("daily_limit", 3))
        # 次数限制的粒度：user = 只按 QQ（跨群共用一份额度），group = 按「群 + QQ」
        self.limit_scope = str(self.config.get("limit_scope") or "user").strip().lower()
        if self.limit_scope not in ("user", "group"):
            self.limit_scope = "user"
        self.recent_avoid = max(0, int(self.config.get("recent_avoid", 5)))
        self.reply_template = str(self.config.get("reply_template") or DEFAULT_REPLY)
        self.no_quota_template = str(self.config.get("no_quota_template") or DEFAULT_NO_QUOTA)
        self.image_enable = bool(self.config.get("image_enable", False))
        self.image_dir = str(self.config.get("image_dir") or "").strip()
        self.pool_file = str(self.config.get("pool_file") or "").strip()
        self.ignore_bot_qq = {
            str(q).strip() for q in (self.config.get("ignore_bot_qq") or []) if str(q).strip()
        }
        self.log_hits = bool(self.config.get("log_hits", True))
        # ---- 彩蛋 ----
        try:
            self.egg_chance = float(self.config.get("egg_chance", 0.03))
        except (TypeError, ValueError):
            self.egg_chance = 0.03
        self.egg_chance = min(max(self.egg_chance, 0.0), 1.0)
        self.egg_daily_max = max(0, int(self.config.get("egg_daily_max", 1)))
        self.egg_template = str(self.config.get("egg_template") or DEFAULT_EGG_TPL)

        # ---- 彩蛋联动点歌 ----
        self.egg_song_enable = bool(self.config.get("egg_song_enable", True))
        self.egg_song_platform = str(self.config.get("egg_song_platform") or "").strip()
        try:
            self.egg_song_gap = float(self.config.get("egg_song_gap", 1.0))
        except (TypeError, ValueError):
            self.egg_song_gap = 1.0
        self.egg_song_timeout = max(5, int(self.config.get("egg_song_timeout", 40)))

        # ---- 妈妈统计 ----
        self.stats_enable = bool(self.config.get("stats_enable", True))
        self.stats_triggers = [
            str(t).strip()
            for t in (
                self.config.get("stats_triggers")
                or ["妈妈统计", "我的妈妈统计", "妈妈数量"]
            )
            if str(t).strip()
        ]
        self.stats_header = str(self.config.get("stats_header") or DEFAULT_STATS_HEADER)
        self.stats_line = str(self.config.get("stats_line") or DEFAULT_STATS_LINE)
        self.stats_egg = str(self.config.get("stats_egg") or DEFAULT_STATS_EGG)
        self.stats_empty = str(self.config.get("stats_empty") or DEFAULT_STATS_EMPTY)
        # 空字符串是合法值（= 不显示这一行），所以不能用 or 回退
        _raw_top = self.config.get("stats_top")
        self.stats_top = DEFAULT_STATS_TOP if _raw_top is None else str(_raw_top)
        # 彩蛋默认只报数量、不参与「次数最多」排名
        self.stats_top_include_egg = bool(
            self.config.get("stats_top_include_egg", False)
        )
        try:
            # 最高次数达到这个值才额外播报；1 = 只要有记录就播报
            self.stats_top_min = max(1, int(self.config.get("stats_top_min", 1)))
        except (TypeError, ValueError):
            self.stats_top_min = 1
        self.stats_show_egg = bool(self.config.get("stats_show_egg", True))
        # 池内声优全部抽到过时追加的祝贺句；空字符串 = 不显示
        _raw_done = self.config.get("stats_all_done")
        self.stats_all_done = (
            DEFAULT_STATS_ALL_DONE if _raw_done is None else str(_raw_done)
        )

        # ---- 吃什么 ----
        self.eat_enable = bool(self.config.get("eat_enable", True))
        self.eat_groups = {
            str(g).strip()
            for g in (self.config.get("eat_enabled_groups") or [])
            if str(g).strip()
        }
        self.eat_bot_ids = {
            str(b).strip()
            for b in (self.config.get("eat_enabled_bot_ids") or [])
            if str(b).strip()
        }
        self.eat_triggers = [
            str(t).strip()
            for t in (self.config.get("eat_triggers") or ["吃什么"])
            if str(t).strip()
        ]
        try:
            self.eat_daily_limit = int(self.config.get("eat_daily_limit", 0))
        except (TypeError, ValueError):
            self.eat_daily_limit = 0
        try:
            self.eat_egg_chance = float(self.config.get("eat_egg_chance", 0.01))
        except (TypeError, ValueError):
            self.eat_egg_chance = 0.01
        self.eat_egg_chance = min(max(self.eat_egg_chance, 0.0), 1.0)
        try:
            self.eat_egg_daily_max = max(0, int(self.config.get("eat_egg_daily_max", 0)))
        except (TypeError, ValueError):
            self.eat_egg_daily_max = 0
        try:
            self.eat_recent_avoid = max(0, int(self.config.get("eat_recent_avoid", 3)))
        except (TypeError, ValueError):
            self.eat_recent_avoid = 3
        self.eat_reply_template = str(
            self.config.get("eat_reply_template") or DEFAULT_EAT_REPLY
        )
        self.eat_egg_template = str(
            self.config.get("eat_egg_template") or DEFAULT_EAT_EGG
        )
        self.eat_no_quota_template = str(
            self.config.get("eat_no_quota_template") or DEFAULT_EAT_NO_QUOTA
        )
        self.eat_nomatch_template = str(
            self.config.get("eat_nomatch_template") or DEFAULT_EAT_NOMATCH
        )
        self.eat_meal_slot_enable = bool(
            self.config.get("eat_meal_slot_enable", True)
        )
        self.eat_late_reminder = str(
            self.config.get("eat_late_reminder") or DEFAULT_EAT_LATE_REMINDER
        )
        self.eat_image_enable = bool(self.config.get("eat_image_enable", True))
        self.eat_image_dir = str(self.config.get("eat_image_dir") or "").strip()
        self.eat_pool_file = str(self.config.get("eat_pool_file") or "").strip()
        self.eat_state_file = self.data_dir / "eat_state.json"

        self.pool = self._load_pool()
        self.eat_pool = self._load_eat_pool()
        self.eat_tag_map: dict[str, list[dict[str, str]]] = {}
        self._build_eat_tag_map()
        self.state: dict[str, dict[str, Any]] = {}
        self.eat_state: dict[str, dict[str, Any]] = {}
        self.stats: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._load_state()
        self._load_stats()
        self._load_eat_state()
        self._migrate_scope()

        # 抽二次元老婆（原 astrbot_plugin_animewife_cn）：整体并入，配置走 wife_* 前缀
        self.wife: WifeFeature | None = None
        try:
            wife_cfg = {
                str(k)[len("wife_") :]: v
                for k, v in dict(self.config or {}).items()
                if str(k).startswith("wife_")
            }
            # 数据目录：默认 data_dir/wife，可用 wife_data_dir 指到老的 animewife 目录复用图缓存
            wife_data = str(self.config.get("wife_data_dir") or "").strip() or str(
                self.data_dir / "wife"
            )
            self.wife = WifeFeature(
                self.context,
                wife_cfg,
                data_dir=wife_data,
                tag="[find_mom/wife]",
            )
        except Exception:
            logger.exception("[find_mom] 抽二次元老婆子模块初始化失败，该功能本次不可用")

        quota_desc = (
            f"每人每天 {self.daily_limit} 次" if self.daily_limit > 0 else "不限次数"
        )
        egg_desc = (
            f"彩蛋 {len(self._eggs())} 人/"
            f"{round(self.egg_chance * 100, 4):g}%（约 1/{round(1 / self.egg_chance) if self.egg_chance > 0 else '∞'}）"
            f"/每日{self.egg_daily_max}次"
            if self._eggs() and self.egg_chance > 0 and self.egg_daily_max > 0
            else "彩蛋关闭"
        )
        logger.info(
            f"[find_mom] 已加载 v1.5.0：池子 {len(self._normals())} 人（{egg_desc}），"
            f"群={sorted(self.enabled_groups) or '不限'}，"
            f"bot={sorted(self.enabled_bot_ids) or '不限'}，"
            f"{quota_desc}，触发词={self.triggers}，"
            f"统计={'开(' + ','.join(self.stats_triggers) + ')' if self.stats_enable else '关'}"
            f"/已记录 {len(self.stats)} 人，"
            f"吃什么="
            + (
                f"开({len(self.eat_pool)}菜/{len(self._eat_eggs())}大餐/"
                f"{len(self.eat_tag_map)}标签/群{sorted(self.eat_groups) or '不限'})"
                if self.eat_enable and self.eat_pool
                else "关"
            )
            + f"，抽老婆="
            + (
                f"开(触发={self.wife.triggers}/每日{self.wife.daily_limit}次/"
                f"群{sorted(self.wife.enabled_groups) or '不限'}/"
                f"彩蛋={self.wife.egg_works})"
                if self.wife is not None and self.wife.enable
                else "关"
            )
            + f"，数据目录={self.data_dir}"
        )

    # ---------------- 数据 ----------------

    def _load_pool(self) -> list[dict[str, str]]:
        candidates: list[Path] = []
        if self.pool_file:
            candidates.append(Path(self.pool_file))
        candidates.append(Path(__file__).with_name("moms.json"))

        for path in candidates:
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
            except FileNotFoundError:
                continue
            except Exception as e:
                logger.error(f"[find_mom] 读取妈妈池 {path} 失败：{e}")
                continue

            items: list[dict[str, str]] = []
            if isinstance(raw, list):
                for row in raw:
                    if not isinstance(row, dict):
                        continue
                    va = str(row.get("va") or "").strip()
                    if not va:
                        continue
                    items.append(
                        {
                            "va": va,
                            "band": str(row.get("band") or "BanG Dream!").strip(),
                            "role": str(row.get("role") or "未知角色").strip(),
                            # "1" 表示彩蛋：不进普通抽签池
                            "egg": "1" if row.get("egg") else "",
                            # 彩蛋可选的联动点歌与专属文案
                            "song": str(row.get("song") or "").strip(),
                            "egg_template": str(row.get("egg_template") or "").strip(),
                        }
                    )
            if items:
                logger.info(f"[find_mom] 妈妈池来源：{path}（{len(items)} 人）")
                return items
            logger.error(f"[find_mom] 妈妈池 {path} 内容为空或格式不对")

        logger.error("[find_mom] 没有可用的妈妈池，功能将不响应")
        return []

    def _load_eat_pool(self) -> list[dict[str, str]]:
        """加载「吃什么」菜单。格式：[{"name":"黄焖鸡米饭","desc":"...","kind":"egg","line":"..."}]"""
        candidates: list[Path] = []
        if self.eat_pool_file:
            candidates.append(Path(self.eat_pool_file))
        candidates.append(Path(__file__).with_name("foods.json"))

        for path in candidates:
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
            except FileNotFoundError:
                continue
            except Exception as e:
                logger.error(f"[find_mom] 读取吃什么菜单 {path} 失败：{e}")
                continue

            items: list[dict[str, str]] = []
            if isinstance(raw, list):
                for row in raw:
                    if not isinstance(row, dict):
                        continue
                    name = str(row.get("name") or row.get("dish") or "").strip()
                    if not name:
                        continue
                    is_egg = str(row.get("kind") or "").lower() == "egg" or bool(
                        row.get("egg")
                    )
                    raw_tags = row.get("tags")
                    if isinstance(raw_tags, str):
                        raw_tags = re.split(r"[,，、\s]+", raw_tags)
                    tags: list[str] = []
                    if isinstance(raw_tags, (list, tuple)):
                        for t in raw_tags:
                            t = str(t).strip()
                            if t and t not in tags:
                                tags.append(t)
                    if is_egg and "大餐" not in tags:
                        tags.append("大餐")
                    items.append(
                        {
                            "name": name,
                            "kind": "egg" if is_egg else "normal",
                            "desc": str(row.get("desc") or "").strip(),
                            "line": str(row.get("line") or "").strip(),
                            "tags": tags,
                        }
                    )
            if items:
                logger.info(
                    f"[find_mom] 吃什么菜单来源：{path}（{len(items)} 道，"
                    f"彩蛋 {sum(1 for x in items if x['kind'] == 'egg')} 道）"
                )
                return items
            logger.error(f"[find_mom] 吃什么菜单 {path} 内容为空或格式不对")

        logger.warning("[find_mom] 没有可用的吃什么菜单，该功能不响应")
        return []

    def _load_state(self) -> None:
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.state = {}
            return
        except Exception as e:
            logger.error(f"[find_mom] 读取次数状态失败：{e}")
            self.state = {}
            return
        self.state = raw if isinstance(raw, dict) else {}

    def _quota_key(self, gid: str, sender_id: str) -> str:
        """次数记录用的键。

        user 模式只按 QQ：同一个人在 A 群抽完 3 次，到 B 群也是 0 次；
        group 模式按「群 + QQ」，每个群各算各的。
        """
        if self.limit_scope == "user":
            return str(sender_id)
        return f"{gid}:{sender_id}"

    def _migrate_scope(self) -> None:
        """把历史的「群:QQ」键合并成「QQ」键（仅 user 模式）。

        老版本按「群 + QQ」计数，切换成全局后这些键会被当成陌生用户，
        等于当天额度重置。这里做一次合并：同一天的用量求和、最近妈妈
        列表拼接，跨天的直接丢弃（本来跨日就清零）。
        """
        if self.limit_scope != "user":
            return
        old_keys = [k for k in self.state if ":" in str(k)]
        if not old_keys:
            return
        today = self._today()
        merged = 0
        for k in old_keys:
            rec = self.state.pop(k, None)
            target = str(k).split(":", 1)[1]
            if not isinstance(rec, dict) or rec.get("date") != today:
                continue
            cur = self.state.get(target)
            if not isinstance(cur, dict) or cur.get("date") != today:
                self.state[target] = rec
            else:
                cur["used"] = int(cur.get("used") or 0) + int(rec.get("used") or 0)
                cur["egg_used"] = int(cur.get("egg_used") or 0) + int(
                    rec.get("egg_used") or 0
                )
                old_recent = [str(x) for x in (rec.get("recent") or [])]
                new_recent = [str(x) for x in (cur.get("recent") or [])]
                cur["recent"] = (new_recent + old_recent)[-20:]
            merged += 1
        try:
            self._save_state()
        except Exception:
            pass
        logger.info(
            f"[find_mom] 次数键已从「群:QQ」迁移为「QQ」：合并 {merged} 条"
            f"（丢弃跨天 {len(old_keys) - merged} 条）"
        )

    def _save_state(self) -> None:
        try:
            tmp = self.state_file.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self.state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self.state_file)
        except Exception as e:
            logger.error(f"[find_mom] 写入次数状态失败：{e}")

    # ---- 统计（跨群合并、跨天不清，按 QQ 聚合）----

    def _load_stats(self) -> None:
        try:
            raw = json.loads(self.stats_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.stats = {}
            return
        except Exception as e:
            logger.error(f"[find_mom] 读取统计失败：{e}")
            self.stats = {}
            return
        self.stats = raw if isinstance(raw, dict) else {}

    def _save_stats(self) -> None:
        try:
            tmp = self.stats_file.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self.stats, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self.stats_file)
        except Exception as e:
            logger.error(f"[find_mom] 写入统计失败：{e}")

    # ---- 吃什么的次数状态（独立文件，和找妈妈互不影响）----

    def _load_eat_state(self) -> None:
        try:
            raw = json.loads(self.eat_state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.eat_state = {}
            return
        except Exception as e:
            logger.error(f"[find_mom] 读取吃什么状态失败：{e}")
            self.eat_state = {}
            return
        self.eat_state = raw if isinstance(raw, dict) else {}

    def _save_eat_state(self) -> None:
        try:
            tmp = self.eat_state_file.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self.eat_state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self.eat_state_file)
        except Exception as e:
            logger.error(f"[find_mom] 写入吃什么状态失败：{e}")

    def _record_stat(
        self, qq: str, mom: dict[str, str], is_egg: bool, nickname: str
    ) -> None:
        """记一位妈妈。同一位（按声优名）只算一次，重复抽到只累加次数。"""
        if not qq or not self.stats_enable:
            return
        va = mom["va"]
        now = datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M")
        rec = self.stats.get(qq)
        if not isinstance(rec, dict):
            rec = {"moms": {}, "first_seen": now, "last_seen": now}
            self.stats[qq] = rec
        moms = rec.get("moms")
        if not isinstance(moms, dict):
            moms = {}
            rec["moms"] = moms
        item = moms.get(va)
        if isinstance(item, dict):
            item["cnt"] = int(item.get("cnt") or 0) + 1
            item["last"] = now
        else:
            moms[va] = {
                "band": mom.get("band") or "未知",
                "egg": bool(is_egg),
                "cnt": 1,
                "first": now,
                "last": now,
            }
        if nickname:
            rec["nick"] = nickname
        rec["last_seen"] = now
        self._save_stats()

    def _stats_text(self, qq: str, nickname: str) -> str:
        """拼统计文本：乐队分布 + 次数最多的妈妈 + 隐藏妈妈。"""
        rec = self.stats.get(qq)
        moms = (rec or {}).get("moms") if isinstance(rec, dict) else None
        if not isinstance(moms, dict) or not moms:
            return _render(self.stats_empty, {"nickname": nickname, "qq": qq})

        band_cnt: dict[str, int] = {}
        egg_cnt = 0      # 抽到过的隐藏妈妈「位数」
        egg_times = 0    # 隐藏妈妈「累计抽中次数」
        # (次数, 最近时间, 声优名, 是否彩蛋)
        ranked: list[tuple[int, str, str, bool]] = []
        for va, info in moms.items():
            if not isinstance(info, dict):
                continue
            cnt = int(info.get("cnt") or 0)
            is_egg = bool(info.get("egg"))
            if is_egg:
                egg_cnt += 1
                egg_times += cnt
            else:
                band = str(info.get("band") or "未知")
                band_cnt[band] = band_cnt.get(band, 0) + 1
            ranked.append((cnt, str(info.get("last") or ""), str(va), is_egg))

        lines = [
            _render(
                self.stats_header,
                {"nickname": nickname, "total": len(moms), "qq": qq},
            )
        ]
        for band, n in sorted(band_cnt.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(_render(self.stats_line, {"band": band, "count": n}))

        # 次数最多的妈妈：彩蛋默认不参与；并列时取最近抽到的那位
        cands = ranked if self.stats_top_include_egg else [x for x in ranked if not x[3]]
        if self.stats_top and cands:
            top_cnt, _last, top_va, _egg = max(cands, key=lambda x: (x[0], x[1]))
            if top_cnt >= self.stats_top_min:
                lines.append(
                    _render(self.stats_top, {"top": top_va, "count": top_cnt})
                )

        # 隐藏妈妈：一次都没抽到过就整行不显示；抽到过则报「累计几次」（彩蛋能重复抽，位数没意义）
        if self.stats_show_egg and egg_cnt > 0:
            lines.append(
                _render(
                    self.stats_egg,
                    {"count": egg_times, "times": egg_times, "which": egg_cnt},
                )
            )

        # 池子里每一位都抽到过 → 结尾祝贺
        if self.stats_all_done:
            pool_vas = {
                str(m.get("va") or "").strip()
                for m in self.pool
                if isinstance(m, dict) and str(m.get("va") or "").strip()
            }
            have = {str(k).strip() for k in moms}
            if pool_vas and pool_vas.issubset(have):
                lines.append(self.stats_all_done)
        return "\n".join(lines)

    # ---------------- 作用域 / 触发词 ----------------

    @staticmethod
    def _today() -> str:
        return datetime.now(BEIJING).strftime("%Y-%m-%d")

    def _base_scope_ok(self, event: AstrMessageEvent) -> bool:
        """两个功能共用的基础筛除：自己发的、非群消息、notice/request、黑名单 bot。"""
        try:
            if str(event.get_sender_id()) == str(event.get_self_id()):
                return False  # 自己的消息
        except Exception:
            pass

        raw = getattr(event.message_obj, "raw_message", None)
        if raw is not None and hasattr(raw, "get"):
            post_type = raw.get("post_type")
            if post_type and post_type != "message":
                return False  # OneBot notice / request 等

        gid = str(event.get_group_id() or "")
        if not gid:
            return False  # 只做群聊

        if self.ignore_bot_qq:
            sender = str(event.get_sender_id() or "")
            if sender in self.ignore_bot_qq:
                return False
        return True

    @staticmethod
    def _self_id_of(event: AstrMessageEvent) -> str:
        try:
            return str(event.get_self_id() or "")
        except Exception:
            return ""

    def _in_scope(self, event: AstrMessageEvent) -> bool:
        """判断这条消息是否属于「找妈妈」的管辖范围。"""
        if not self._base_scope_ok(event):
            return False
        gid = str(event.get_group_id() or "")
        if self.enabled_groups and gid not in self.enabled_groups:
            return False
        if self.enabled_bot_ids and self._self_id_of(event) not in self.enabled_bot_ids:
            return False
        return True

    def _eat_in_scope(self, event: AstrMessageEvent) -> bool:
        """「吃什么」有自己独立的群白名单与 bot 白名单，不跟找妈妈共用。"""
        if not self._base_scope_ok(event):
            return False
        gid = str(event.get_group_id() or "")
        if self.eat_groups and gid not in self.eat_groups:
            return False
        if self.eat_bot_ids and self._self_id_of(event) not in self.eat_bot_ids:
            return False
        return True

    @staticmethod
    def _plain_text(event: AstrMessageEvent) -> str:
        """只取 Plain 段，丢掉 @ / 图片 / 引用等，避免 At 段污染触发词判断。"""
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
        """命中返回触发词，否则 None。要求触发词占据整句（允许少量尾巴）。"""
        text = _pure(raw_text)
        if not text:
            return None
        for trigger in triggers:
            key = _pure(trigger)
            if not key:
                continue
            if text == key:
                return trigger
            if text.startswith(key) and len(text) - len(key) <= self.max_residual:
                return trigger
            if text.endswith(key) and len(text) - len(key) <= self.max_residual:
                return trigger
        return None

    def _match_trigger(self, raw_text: str) -> str | None:
        """抽签触发词的快捷入口（保留旧调用方式）。"""
        return self._match_any(raw_text, self.triggers)

    # ---------------- 抽签 / 配额 ----------------

    def _normals(self) -> list[dict[str, str]]:
        """普通池：彩蛋不进这里，正常抽签永远抽不到。"""
        return [m for m in self.pool if not m.get("egg")] or list(self.pool)

    def _eggs(self) -> list[dict[str, str]]:
        return [m for m in self.pool if m.get("egg")]

    def _pick_mom(self, recent: list[str]) -> dict[str, str]:
        avoid = set(recent[-self.recent_avoid :]) if self.recent_avoid else set()
        base = self._normals()
        candidates = [m for m in base if m["va"] not in avoid]
        return random.choice(candidates or base)

    def _roll_egg(self, record: dict[str, Any]) -> dict[str, str] | None:
        """彩蛋命中判定：概率 × 每日上限，二者都满足才返回彩蛋条目。"""
        eggs = self._eggs()
        if not eggs or self.egg_chance <= 0 or self.egg_daily_max <= 0:
            return None
        if int(record.get("egg_used") or 0) >= self.egg_daily_max:
            return None
        if random.random() >= self.egg_chance:
            return None
        # 彩蛋之间也轮换：只避开「上一个」彩蛋，避免连续重复（只有 1 个彩蛋时等同于无操作）
        recent = record.get("recent")
        recent = [str(x) for x in recent] if isinstance(recent, list) else []
        egg_names = {e["va"] for e in eggs}
        last_egg = next((x for x in reversed(recent) if x in egg_names), None)
        candidates = [e for e in eggs if e["va"] != last_egg]
        return random.choice(candidates or eggs)

    # ---------------- 吃什么 ----------------

    def _eat_normals(self) -> list[dict[str, Any]]:
        return [d for d in self.eat_pool if d.get("kind") != "egg"]

    def _eat_eggs(self) -> list[dict[str, Any]]:
        return [d for d in self.eat_pool if d.get("kind") == "egg"]

    def _build_eat_tag_map(self) -> None:
        """{分类标签: [菜品, ...]}，去重保序。"""
        tag_map: dict[str, list[dict[str, Any]]] = {}
        for dish in self.eat_pool:
            for tag in dish.get("tags") or []:
                tag_map.setdefault(tag, []).append(dish)
        self.eat_tag_map = tag_map

    def _eat_search(self, keyword: str) -> tuple[list[dict[str, Any]], str]:
        """按关键词找菜：先精确分类 → 分类模糊 → 菜名包含。

        返回 (候选列表, 命中方式)；命中方式："tag" / "tag_fuzzy" / "name" / ""。
        """
        kw = _pure(keyword)
        if not kw:
            return [], ""
        if kw in self.eat_tag_map:
            return list(self.eat_tag_map[kw]), "tag"
        fuzzy: list[dict[str, Any]] = []
        for tag, dishes in self.eat_tag_map.items():
            if kw in tag or tag in kw:
                for d in dishes:
                    if d not in fuzzy:
                        fuzzy.append(d)
        if fuzzy:
            return fuzzy, "tag_fuzzy"
        by_name = [d for d in self.eat_pool if kw in d["name"]]
        if by_name:
            return by_name, "name"
        return [], ""

    def _pick_dish(
        self,
        recent: list[str],
        pool: list[dict[str, Any]] | None = None,
        slot: str = "meal",
    ) -> dict[str, Any]:
        """从池子里抽一道，避开最近吃过的。

        - 指定了 pool（按关键词/分类点抽）时不再做时段偏好；
        - 随机抽且开了时段策略时：早餐时段优先「早餐」标签，深夜优先「清淡」「汤品」；
        - 若偏好分类里全是最近吃过的，退回原本的池子，不会抽不出东西。
        """
        base = list(pool) if pool else list(self.eat_pool)
        avoid = set(recent[-self.eat_recent_avoid :]) if self.eat_recent_avoid else set()

        def _without_recent(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            kept = [d for d in items if d["name"] not in avoid]
            return kept or items

        if pool is None and self.eat_meal_slot_enable:
            if slot == "breakfast":
                prefs = ("早餐",)
            elif slot == "late_night":
                prefs = ("清淡", "汤品")
            else:
                prefs = ()
            if prefs:
                narrowed = [
                    d
                    for d in base
                    if d.get("kind") != "egg"
                    and any(t in (d.get("tags") or []) for t in prefs)
                ]
                if narrowed:
                    base = narrowed
        candidates = _without_recent(base)
        return random.choice(candidates)

    @staticmethod
    def _eat_slot_now() -> str:
        return _eat_meal_slot(datetime.now(BEIJING).hour)

    def _match_eat(self, raw_text: str) -> tuple[str, str] | None:
        """「吃什么」专用匹配：返回 (触发词, 关键词)；关键词为空表示随机抽。

        和 _match_any 的区别：允许「吃什么 + 关键词」（如「吃什么 烧烤」），
        关键词交给 _eat_search 去认；认不出来再决定是提示还是忽略。
        """
        text = _pure(raw_text)
        if not text:
            return None
        for trigger in self.eat_triggers:
            key = _pure(trigger)
            if not key:
                continue
            if text == key:
                return trigger, ""
            if text.startswith(key):
                rest = text[len(key) :]
                if len(rest) <= self.max_residual:
                    return trigger, ""
                if _EAT_KW_MAX >= len(rest) > self.max_residual:
                    return trigger, rest
                continue
            if text.endswith(key) and len(text) - len(key) <= self.max_residual:
                return trigger, ""
        return None

    def _find_image(self, mom: str) -> Path | None:
        """找妈妈的配图入口。"""
        if not self.image_enable:
            return None
        return self._find_image_in(self.image_dir, mom)

    def _find_eat_image(self, dish: str) -> Path | None:
        """吃什么的配图入口。"""
        if not self.eat_image_enable:
            return None
        return self._find_image_in(self.eat_image_dir, dish)

    def _find_image_in(self, image_dir: str, key: str) -> Path | None:
        """按名字找图。支持「一个对象多张图」：

        1. 子目录优先：<dir>/<名字>/ 下的所有图，随机取一张；
        2. 扁平目录精确同名（老结构，一人一张）；
        3. 扁平目录 <名字>_1.jpg / <名字>-1.jpg 这类编号；
        4. 最后退到「文件名包含该名字」的老兜底。
        """
        if not image_dir:
            return None
        directory = Path(image_dir)
        if not directory.is_dir():
            return None

        if key:
            sub = directory / key
            if sub.is_dir():
                try:
                    pool = [
                        p
                        for p in sub.iterdir()
                        if p.is_file() and p.suffix.lower() in _IMAGE_EXTS
                    ]
                except OSError:
                    pool = []
                if pool:
                    return random.choice(pool)

        try:
            files = [
                p
                for p in directory.iterdir()
                if p.is_file() and p.suffix.lower() in _IMAGE_EXTS
            ]
        except OSError:
            return None
        if not key:
            return None

        exact = [p for p in files if p.stem == key]
        if exact:
            return random.choice(exact)

        numbered = [
            p for p in files if p.stem.startswith(key + "_") or p.stem.startswith(key + "-")
        ]
        if numbered:
            return random.choice(numbered)

        for path in files:
            if key in path.stem:
                return path
        return None

    async def _play_egg_song(self, event: AstrMessageEvent, song: str) -> bool:
        """彩蛋联动点歌：复用 astrbot_plugin_music 的搜索 + 发送能力。

        任何一步失败都只记日志，绝不影响彩蛋消息本身。
        """
        if not self.egg_song_enable or not song:
            return False
        try:
            meta = self.context.get_registered_star("astrbot_plugin_music")
        except Exception as e:
            logger.warning(f"[find_mom] 获取点歌插件失败：{e}")
            return False
        music = getattr(meta, "star_cls", None) if meta else None
        if music is None or not hasattr(music, "sender"):
            logger.warning("[find_mom] 点歌插件未加载，跳过联动点歌")
            return False

        async def _do() -> bool:
            player = (
                music.get_player(name=self.egg_song_platform)
                if self.egg_song_platform
                else music.get_player(default=True)
            )
            if not player:
                logger.warning(f"[find_mom] 点歌无可用播放器：{self.egg_song_platform or '默认'}")
                return False
            songs = await player.fetch_songs(keyword=song, limit=1)
            if not songs:
                logger.warning(f"[find_mom] 点歌搜不到《{song}》")
                return False
            await music.sender.send_song(event, player, songs[0])
            return True

        try:
            ok = await asyncio.wait_for(_do(), timeout=self.egg_song_timeout)
        except asyncio.TimeoutError:
            logger.warning(f"[find_mom] 点歌《{song}》超时（{self.egg_song_timeout}s）")
            return False
        except Exception as e:
            logger.error(f"[find_mom] 点歌《{song}》异常：{e}", exc_info=True)
            return False
        logger.info(f"[find_mom] 彩蛋联动点歌《{song}》{'成功' if ok else '未发送'}")
        return ok

    # ---------------- 主逻辑 ----------------

    def _build_chain(self, text: str, image_path: Path | None):
        chain: list[Any] = []
        if image_path is not None:
            try:
                segments = text.split(IMG_TOKEN)
                for idx, seg in enumerate(segments):
                    if seg:
                        chain.append(Plain(seg))
                    if idx < len(segments) - 1:
                        chain.append(Image.fromFileSystem(str(image_path)))
            except Exception as e:
                logger.error(f"[find_mom] 组装图片消息失败，退回纯文字：{e}")
                chain = [Plain(text.replace(IMG_TOKEN, ""))]
        else:
            plain = text.replace(IMG_TOKEN, "")
            chain = [Plain(plain)] if plain else []
        return chain

    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE,
        priority=9000,  # 高于 group_chat_plus(-1)，低于 quiet_mode 的静默总闸(10050)
    )
    async def on_group_message(self, event: AstrMessageEvent, *args: Any, **kwargs: Any):
        try:
            # 抽二次元老婆：独立开关、独立群白名单，不依赖找妈妈的池子是否加载成功
            if self.wife is not None and self.wife.enable:
                if await self.wife.try_handle(event):
                    return

            plain = self._plain_text(event)
            gid = str(event.get_group_id())
            sender_id = str(event.get_sender_id() or "")
            nickname = ""
            try:
                nickname = str(event.get_sender_name() or "").strip()
            except Exception:
                nickname = ""
            if not nickname:
                nickname = sender_id or "你"

            # 吃什么：独立功能，自己的群白名单、次数、菜单；不消耗找妈妈次数。
            # 必须排在下面的 enable / _in_scope 之前 —— 否则「只开了吃什么」的群
            # 会因为不在找妈妈的群白名单里而被直接拦掉。
            if self.eat_enable and self.eat_pool and self._eat_in_scope(event):
                eat_hit = self._match_eat(plain)
                if eat_hit is not None:
                    await self._handle_eat(
                        event, gid, sender_id, nickname, keyword=eat_hit[1]
                    )
                    return

            if not self.enable or not self.pool:
                return
            if not self._in_scope(event):
                return

            # 统计指令：不消耗抽签次数，优先于抽签判断
            if (
                self.stats_enable
                and sender_id
                and self._match_any(plain, self.stats_triggers)
            ):
                async with self._lock:
                    reply = self._stats_text(sender_id, nickname)
                await self._send_and_stop(event, self._build_chain(reply, None))
                if self.log_hits:
                    logger.info(f"[find_mom] 统计 group={gid} sender={sender_id}")
                return

            if not self._match_any(plain, self.triggers):
                return

            key = self._quota_key(gid, sender_id)
            today = self._today()

            async with self._lock:
                record = self.state.get(key)
                if not isinstance(record, dict) or record.get("date") != today:
                    record = {"date": today, "used": 0, "recent": []}
                    self.state[key] = record

                used = int(record.get("used") or 0)
                exhausted = self.daily_limit > 0 and used >= self.daily_limit
                mom: dict[str, str] | None = None
                is_egg = False
                if exhausted:
                    remain_text = "0"
                else:
                    recent = record.get("recent")
                    if not isinstance(recent, list):
                        recent = []
                    egg = self._roll_egg(record)
                    if egg is not None:
                        # 彩蛋：不消耗普通次数，只计彩蛋自己的每日上限
                        is_egg = True
                        mom = egg
                        record["egg_used"] = int(record.get("egg_used") or 0) + 1
                        record["recent"] = ([str(x) for x in recent] + [mom["va"]])[-20:]
                        self.state[key] = record
                        self._save_state()
                        self._record_stat(sender_id, mom, True, nickname)
                        remain_text = (
                            str(max(self.daily_limit - used, 0))
                            if self.daily_limit > 0
                            else "不限"
                        )
                    else:
                        mom = self._pick_mom([str(x) for x in recent])
                        record["used"] = used + 1
                        record["recent"] = ([str(x) for x in recent] + [mom["va"]])[-20:]
                        self.state[key] = record
                        self._save_state()
                        self._record_stat(sender_id, mom, False, nickname)
                        remain_text = (
                            str(self.daily_limit - int(record["used"]))
                            if self.daily_limit > 0
                            else "不限"
                        )

            if exhausted:
                text = _render(
                    self.no_quota_template,
                    {"nickname": nickname, "limit": self.daily_limit, "used": used},
                )
                await self._send_and_stop(event, self._build_chain(text, None))
                if self.log_hits:
                    logger.info(
                        f"[find_mom] 次数已用完 group={gid} sender={sender_id} used={used}"
                    )
                return

            if mom is None:  # 理论上不会发生，防御性返回
                return

            # 彩蛋支持每人一条专属文案（moms.json 里的 egg_template），没写就用全局模板
            if is_egg:
                tpl = mom.get("egg_template") or self.egg_template
            else:
                tpl = self.reply_template
            text = _render(
                tpl,
                {
                    "nickname": nickname,
                    "mom": mom["va"],
                    "band": mom["band"],
                    "role": mom["role"],
                    "remain": remain_text,
                    "limit": self.daily_limit,
                    "qq": sender_id,
                    "song": mom.get("song") or "",
                },
            )
            if "{image}" in text:
                text = text.replace("{image}", IMG_TOKEN)
            else:
                # 模板里没写 {image} 时，默认把图放最前面
                text = IMG_TOKEN + text

            chain = self._build_chain(text, self._find_image(mom["va"]))
            await self._send_and_stop(event, chain)

            if self.log_hits:
                tag = "彩蛋" if is_egg else "抽中"
                logger.info(
                    f"[find_mom] {tag} group={gid} sender={sender_id} "
                    f"mom={mom['va']}（{mom['band']}/{mom['role']}）remain={remain_text}"
                )

            # 彩蛋联动点歌：放在彩蛋消息之后，失败只记日志
            if is_egg and mom.get("song"):
                if self.egg_song_gap > 0:
                    await asyncio.sleep(self.egg_song_gap)
                await self._play_egg_song(event, mom["song"])
        except Exception as e:
            logger.error(f"[find_mom] on_group_message 异常：{e}", exc_info=True)

    async def _handle_eat(
        self,
        event: AstrMessageEvent,
        gid: str,
        sender_id: str,
        nickname: str,
        keyword: str = "",
    ) -> None:
        """「吃什么」主流程：认关键词(分类/菜名) → 抽菜 → 配图 → 直发。"""
        today = self._today()
        key = sender_id or f"{gid}:anon"
        slot = self._eat_slot_now()
        kw = _pure(keyword)
        pool: list[dict[str, Any]] | None = None

        # 关键词：优先当分类/菜名去认；认不出来给提示（太长的句子视为闲聊不回应）
        if kw and kw not in _EAT_KW_STOP:
            found, how = self._eat_search(kw)
            if found:
                pool = found
            else:
                if len(kw) <= 6:
                    text = _render(
                        self.eat_nomatch_template,
                        {
                            "nickname": nickname,
                            "keyword": kw,
                            "limit": self.eat_daily_limit,
                            "qq": sender_id,
                        },
                    )
                    await self._send_and_stop(event, self._build_chain(text, None))
                    if self.log_hits:
                        logger.info(
                            f"[find_mom] 吃什么无匹配 group={gid} sender={sender_id} kw={kw}"
                        )
                return
        is_random = pool is None

        async with self._lock:
            record = self.eat_state.get(key)
            if not isinstance(record, dict) or record.get("date") != today:
                record = {"date": today, "used": 0, "egg_used": 0, "recent": []}
                self.eat_state[key] = record

            used = int(record.get("used") or 0)
            if self.eat_daily_limit > 0 and used >= self.eat_daily_limit:
                text = _render(
                    self.eat_no_quota_template,
                    {"nickname": nickname, "limit": self.eat_daily_limit, "used": used},
                )
                await self._send_and_stop(event, self._build_chain(text, None))
                if self.log_hits:
                    logger.info(
                        f"[find_mom] 吃什么次数用完 group={gid} sender={sender_id} used={used}"
                    )
                return

            recent = record.get("recent")
            recent = [str(x) for x in recent] if isinstance(recent, list) else []

            dish = self._pick_dish(recent, pool=pool, slot=slot)
            is_egg = dish.get("kind") == "egg"
            if is_egg:
                record["egg_used"] = int(record.get("egg_used") or 0) + 1
            else:
                record["used"] = used + 1
            record["recent"] = (recent + [dish["name"]])[-20:]
            self.eat_state[key] = record
            self._save_eat_state()

            remain = (
                "不限"
                if self.eat_daily_limit <= 0
                else str(max(self.eat_daily_limit - int(record.get("used") or 0), 0))
            )
            template = self.eat_egg_template if is_egg else self.eat_reply_template
            text = _render(
                template,
                {
                    "nickname": nickname,
                    "dish": dish["name"],
                    "desc": dish.get("desc") or "",
                    "line": dish.get("line") or "",
                    "remain": remain,
                    "limit": self.eat_daily_limit,
                    "qq": sender_id,
                    "keyword": kw,
                },
            )
            if (
                is_random
                and not is_egg
                and self.eat_meal_slot_enable
                and slot == "late_night"
                and self.eat_late_reminder
                and self.eat_late_reminder not in text
            ):
                text = f"{text}\n{self.eat_late_reminder}"

        if "{image}" in text:
            text = text.replace("{image}", IMG_TOKEN)
        else:
            text = IMG_TOKEN + text

        chain = self._build_chain(text, self._find_eat_image(dish["name"]))
        await self._send_and_stop(event, chain)

        if self.log_hits:
            tag = "吃什么大餐" if is_egg else "吃什么"
            logger.info(
                f"[find_mom] {tag} group={gid} sender={sender_id} "
                f"dish={dish['name']} kw={kw or '-'} slot={slot} remain={remain}"
            )

    async def _send_and_stop(self, event: AstrMessageEvent, chain: list[Any]) -> None:
        """直发 + 阻断后续插件（避免 chatplus 对「找妈妈」再回一句）。"""
        try:
            if chain:
                await event.send(event.chain_result(chain))
        finally:
            event.stop_event()

    async def terminate(self):
        """插件卸载/重载时收掉抽老婆子模块的后台任务。"""
        if self.wife is None:
            return
        try:
            await self.wife.shutdown()
        except Exception:
            logger.exception("[find_mom] 抽二次元老婆子模块关闭异常")
