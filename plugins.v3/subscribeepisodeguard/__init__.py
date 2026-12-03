"""
SubscribeEpisodeGuard（订阅集数守卫）v3.1.0

兼容 MoviePilot V3（media_source + media_id 统一媒体身份）。

问题：周更剧订阅时 TMDB 集数尚未更新全，MoviePilot 按旧总集数误判"已下完"提前
     结项（写历史+删订阅）；之后 TMDB 涨集数，已完成订阅没有复活机制，缺集无人追。

双保险：
  实时保护（仅使用官方链事件扩展口，不 monkey-patch 主程序）：
    结项急刹 SubscribeCompletionCheck：订阅结项前一票否决（cancel=True），命中
        "疑似过早完成"规则时阻止结项，订阅继续存活等 TMDB 追平。
    集数缓兵 SubscribeEpisodesRefresh(scene=precheck)：完成判定前 total_episode +1
        兜底抬高（默认关闭，与结项急刹二选一）。
  每日巡检（官方 get_service 注册的每日 cron）：
    扫近 N 天已完成的电视剧订阅历史，比对 TMDB 当前季集数：上涨且仍有缺口
    → 通知；auto_resubscribe=true 时自动重建订阅（默认关）。

Requires: MoviePilot >= v3.0.0
"""
import datetime
from typing import Any, Dict, List, Optional, Tuple

from apscheduler.triggers.cron import CronTrigger

from app.core.context import MediaType
from app.core.event import Event, eventmanager
from app.db.models.subscribehistory import SubscribeHistory
from app.db.subscribe_oper import SubscribeOper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas.types import ChainEventType, EventType, MediaSource, NotificationType
from app.schemas.event import (SubscribeCompletionCheckEventData,
                               SubscribeEpisodesRefreshEventData)
from app.chain.media import MediaChain
from app.chain.tmdb import TmdbChain

PLUGIN_SOURCE = "SubscribeEpisodeGuard"

# 视为"不再更新"的 TMDB 状态
FINISHED_STATUSES = {"ended", "cancelled"}


# ---------------------------------------------------------------------------
# 纯判定函数（无 MP 运行时依赖，可独立单测）
# ---------------------------------------------------------------------------

def parse_dt(value: Any) -> Optional[datetime.datetime]:
    """宽容解析订阅表里的时间字符串。"""
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, str):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.datetime.strptime(value.strip(), fmt)
            except ValueError:
                continue
    return None


def parse_date(value: Any) -> Optional[datetime.date]:
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        try:
            return datetime.datetime.strptime(value.strip(), "%Y-%m-%d").date()
        except ValueError:
            return None
    return None


def covered_max_episode(subscribe: Any) -> int:
    """订阅事实（note / episode_priority）里已覆盖的最高集号。"""
    max_ep = 0
    for e in (getattr(subscribe, "note", None) or []):
        try:
            max_ep = max(max_ep, int(e))
        except (TypeError, ValueError):
            continue
    for k in (getattr(subscribe, "episode_priority", None) or {}):
        try:
            max_ep = max(max_ep, int(k))
        except (TypeError, ValueError):
            continue
    return max_ep


def covered_episodes(item: Any) -> set:
    """已覆盖集号集合：优先 episode_priority（下载事实），退回 note。"""
    out = set()
    eprio = getattr(item, "episode_priority", None) or {}
    if isinstance(eprio, dict):
        for k, v in eprio.items():
            try:
                if v and int(float(v)) > 0:
                    out.add(int(k))
            except (TypeError, ValueError):
                continue
    note = getattr(item, "note", None) or []
    if isinstance(note, (list, tuple, set)):
        for e in note:
            try:
                out.add(int(e))
            except (TypeError, ValueError):
                continue
    return out


def is_premature_completion(*,
                            media_type: str,
                            manual_total_episode: bool,
                            subscribe_created: Optional[datetime.datetime],
                            tmdb_status: Optional[str],
                            latest_episode_air_date: Optional[datetime.date],
                            series_first_air_date: Optional[datetime.date] = None,
                            now: Optional[datetime.datetime] = None,
                            grace_days: int = 14,
                            recent_ep_days: int = 21) -> Tuple[bool, str, Dict[str, Any]]:
    """
    是否疑似"过早完成"。全部条件满足才 True；任一不满足保守放行结项。
    media_type 与 Subscribe.type 存值一致，电视剧为 '电视剧'。
    宽限期锚点 = max(订阅创建, 剧集首播)：提前订阅未开播剧时，保护期从开播起算，
    而不是订阅创建起算（否则剧晚于订阅 14 天以上开播会漏保护）。
    返回 (是否过早, 判定文案, 明细 dict)；明细供详情页记录展示。
    """
    now = now or datetime.datetime.now()
    detail: Dict[str, Any] = {}
    if media_type != "电视剧":
        return False, "非电视剧订阅", detail
    if manual_total_episode:
        return False, "用户手动指定总集数，不干预", detail
    if not subscribe_created:
        return False, "订阅创建时间缺失，保守放行", detail
    anchor, anchor_src = subscribe_created, "订阅创建"
    if series_first_air_date:
        first_dt = datetime.datetime.combine(series_first_air_date, datetime.time.min)
        if first_dt > anchor:
            anchor, anchor_src = first_dt, "剧集首播"
    age_days = (now - anchor).days
    detail.update({"anchor_src": anchor_src, "age_days": age_days,
                   "grace_days": grace_days})
    if age_days > grace_days:
        return False, f"{anchor_src}距今 {age_days} 天，超宽限期 {grace_days} 天", detail
    if (tmdb_status or "").strip().lower() in FINISHED_STATUSES:
        detail["tmdb_status"] = tmdb_status
        return False, f"TMDB 已标记完结（{tmdb_status}）", detail
    if latest_episode_air_date is None:
        return False, "无最新集首播日期，保守放行", detail
    gap = (now.date() - latest_episode_air_date).days
    detail.update({"gap_days": gap, "recent_ep_days": recent_ep_days})
    if gap > recent_ep_days:
        return False, f"最新集已播 {gap} 天（>{recent_ep_days}），不像仍在更新", detail
    return True, (f"{anchor_src} {age_days} 天内、TMDB 未完结、最新集 {gap} 天前刚播，"
                  f"当前总集数可能未更新全"), detail


# 判定明细中不参与"有信息量放行记录"的原因（噪声：电影/手动集数每部都命中）
NOISE_PASS_REASONS = ("非电视剧订阅", "用户手动指定总集数，不干预")

LOG_KEEP_MAX = 500
LOG_KEEP_DAYS = 90


def prune_guard_logs(logs: List[dict], now: Optional[datetime.datetime] = None,
                     keep_max: int = LOG_KEEP_MAX,
                     keep_days: int = LOG_KEEP_DAYS) -> List[dict]:
    """日志裁剪：仅保留 keep_days 天内、最多 keep_max 条（按写入顺序尾部保留）。"""
    now = now or datetime.datetime.now()
    cutoff = now - datetime.timedelta(days=keep_days)
    out = []
    for item in logs or []:
        if not isinstance(item, dict):
            continue
        t = parse_dt(item.get("time"))
        if t and t >= cutoff:
            out.append(item)
    return out[-keep_max:]


def should_raise_total(*, current_total: int, covered_max: int) -> bool:
    """已覆盖最高集号追平 TMDB 总集数 → 处于完成临界点。"""
    return current_total > 0 and covered_max >= current_total


# ---------------------------------------------------------------------------
# 插件主体
# ---------------------------------------------------------------------------

class SubscribeEpisodeGuard(_PluginBase):
    # 插件名称
    plugin_name = "订阅集数守卫"
    # 插件描述
    plugin_desc = "防止周更剧因 TMDB 集数滞后被订阅提前结项：否决过早完成 + 每日巡检已结项订阅，告警/自动复活。"
    # 插件图标
    plugin_icon = "subscribe.png"
    # 插件版本
    plugin_version = "3.1.0"
    # 插件作者
    plugin_author = "totobo"
    # 作者主页
    author_url = "https://github.com/totobo/MoviePilot-Plugins"
    # 插件配置项ID前缀
    plugin_config_prefix = "subscribeepisodeguard_"
    # 加载顺序
    plugin_order = 99
    # 加载类型
    autostart = True

    # 运行参数（__init__ 中给默认值，__update_config 刷新）
    _enabled = False
    _mode = "observe"
    _grace_days = 14
    _recent_ep_days = 21
    _enable_completion_veto = True
    _enable_refresh_raise = False
    _sweep_enable = True
    _sweep_days = 30
    _auto_resubscribe = False
    _notify_user = ""
    _exclude_keywords = ""
    _sweep_aired_only = True

    _tmdb_module = None
    _last_manual_report = ""

    def init_plugin(self, config: dict = None):
        if config:
            self.__update_config(config)

    def __update_config(self, config: Dict[str, Any]):
        """更新配置：官方 '已保存' 事件模式，配置变化即生效。"""
        self._enabled = bool(config.get("enabled"))
        self._mode = config.get("enabled_mode") or "observe"
        try:
            self._grace_days = max(1, int(config.get("grace_days") or 14))
            self._recent_ep_days = max(1, int(config.get("recent_ep_days") or 21))
            self._sweep_days = max(1, int(config.get("sweep_days") or 30))
        except (TypeError, ValueError):
            pass
        # 实时保护方式：veto 结项急刹 / raise 集数缓兵 / both / none（默认 veto）
        intervention = (config.get("intervention") or "veto").strip().lower()
        if intervention not in ("veto", "raise", "both", "none"):
            intervention = "veto"
        self._enable_completion_veto = intervention in ("veto", "both")
        self._enable_refresh_raise = intervention in ("raise", "both")
        self._sweep_enable = config.get("sweep_enable") is not False
        self._auto_resubscribe = config.get("auto_resubscribe") is True
        self._notify_user = config.get("notify_user") or ""
        self._exclude_keywords = config.get("exclude_keywords") or ""
        self._sweep_aired_only = config.get("sweep_aired_only") is not False
        logger.info(f"订阅集数守卫配置更新：enable={self._enabled} mode={self._mode} "
                    f"grace={self._grace_days}d veto={self._enable_completion_veto} "
                    f"raise={self._enable_refresh_raise} sweep={self._sweep_enable}/{self._sweep_days}d "
                    f"aired_only={self._sweep_aired_only} "
                    f"auto_resub={self._auto_resubscribe}")

    def get_state(self) -> bool:
        return self._enabled

    def stop_service(self):
        pass

    def get_service(self) -> List[Dict[str, Any]]:
        """注册公共定时服务：每日 09:30 巡检已结项订阅。"""
        if self._enabled and self._sweep_enable:
            return [
                {
                    "id": "SubscribeEpisodeGuardSweep",
                    "name": "订阅集数守卫：已结项订阅巡检",
                    "trigger": CronTrigger.from_crontab("30 9 * * *"),
                    "func": self._sweep_job,
                    "kwargs": {}
                }
            ]
        return []

    # ------------------------------------------------------------------
    # TMDB 工具
    # ------------------------------------------------------------------

    def _tmdb(self):
        """惰性获取 TMDB 链（V3 Chain 接口）。"""
        if self._tmdb_module is None:
            try:
                self._tmdb_module = TmdbChain()
            except Exception as e:
                logger.warning(f"订阅集数守卫：TMDB 链获取失败：{e}")
        return self._tmdb_module

    @staticmethod
    def _identity(obj: Any) -> Tuple[Optional[str], Optional[str]]:
        """V3 统一媒体身份 media_source + media_id（兼容 V2 残留 tmdbid）。"""
        if obj is None:
            return None, None
        source = getattr(obj, "media_source", None)
        media_id = getattr(obj, "media_id", None)
        if source and media_id:
            return str(source), str(media_id)
        legacy = getattr(obj, "tmdbid", None)
        if legacy:
            return MediaSource.TMDB.value, str(legacy)
        return None, None

    def _tmdb_id(self, obj: Any, mtype: Optional[MediaType] = MediaType.TV) -> Optional[int]:
        """把实体的媒体身份换算成 TMDB ID；非 TMDB 来源走一次识别。"""
        source, media_id = self._identity(obj)
        if not source or not media_id:
            return None
        if source == MediaSource.TMDB.value:
            try:
                return int(media_id)
            except (TypeError, ValueError):
                return None
        try:
            mediainfo = MediaChain().recognize_media(
                media_source=MediaSource(source), media_id=media_id,
                mtype=mtype or MediaType.TV)
            return int(mediainfo.tmdb_id) if mediainfo and mediainfo.tmdb_id else None
        except Exception as e:
            logger.debug(f"订阅集数守卫：媒体身份换算 TMDB 失败 {source}:{media_id} -> {e}")
            return None

    def _season_detail(self, tmdbid: Optional[int], season: Optional[int]) -> Optional[dict]:
        if not tmdbid or season is None:
            return None
        tmdb = self._tmdb()
        if not tmdb:
            return None
        try:
            info = tmdb.tmdb_info(tmdbid=tmdbid, mtype=MediaType.TV, season=season)
            return info if isinstance(info, dict) else None
        except Exception as e:
            logger.debug(f"订阅集数守卫：TMDB 季详情失败 tmdb={tmdbid} S{season}: {e}")
            return None

    def _series_detail(self, tmdbid: Optional[int]) -> Optional[dict]:
        if not tmdbid:
            return None
        tmdb = self._tmdb()
        if not tmdb:
            return None
        try:
            info = tmdb.tmdb_info(tmdbid=tmdbid, mtype=MediaType.TV)
            return info if isinstance(info, dict) else None
        except Exception:
            return None

    def _series_status(self, tmdbid: Optional[int]) -> Optional[str]:
        return (self._series_detail(tmdbid) or {}).get("status")

    @staticmethod
    def _latest_air_date(season_detail: Optional[dict]) -> Optional[datetime.date]:
        dates = [parse_date(ep.get("air_date")) for ep in ((season_detail or {}).get("episodes") or [])
                 if isinstance(ep, dict)]
        dates = [d for d in dates if d]
        return max(dates) if dates else None

    def _is_excluded(self, name: Optional[str]) -> bool:
        if not name or not self._exclude_keywords:
            return False
        return any(k.strip() and k.strip() in name for k in self._exclude_keywords.splitlines())

    # ------------------------------------------------------------------
    # 处理记录（详情页数据源：PluginDataOper 键值存储，卸载即净）
    # ------------------------------------------------------------------

    def _append_guard_log(self, action: str, subscribe: Any = None, reason: str = "",
                          hit: Optional[bool] = None, extra: Optional[dict] = None,
                          **fields):
        """追加一条处理记录；任何失败只记 debug，绝不影响守卫主流程。

        fields 允许调用方直接补充 name/season/subscribe_id 等字段（巡检缺口记录用）。
        """
        try:
            entry = {
                "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "action": action,
                "hit": hit,
                "mode": self._mode,
                "name": getattr(subscribe, "name", None) if subscribe is not None else None,
                "season": getattr(subscribe, "season", None) if subscribe is not None else None,
                "subscribe_id": getattr(subscribe, "id", None) if subscribe is not None else None,
                "reason": reason,
            }
            if subscribe is not None:
                entry["total_episode"] = getattr(subscribe, "total_episode", None)
            if extra:
                entry.update(extra)
            for key, value in fields.items():
                if value is not None:
                    entry[key] = value
            logs = self.get_data("guard_logs") or []
            if not isinstance(logs, list):
                logs = []
            logs.append(entry)
            self.save_data("guard_logs", prune_guard_logs(logs))
        except Exception as e:
            logger.debug(f"[守卫] 处理记录写入失败（已忽略）：{e}")

    def _guard_logs(self) -> List[dict]:
        logs = self.get_data("guard_logs") or []
        if not isinstance(logs, list):
            return []
        return logs

    # ------------------------------------------------------------------
    # 实时保护·结项急刹：否决过早完成（主挂载点）
    # ------------------------------------------------------------------

    @eventmanager.register(ChainEventType.SubscribeCompletionCheck)
    def on_completion_check(self, event: Event):
        if not self._enabled or not self._enable_completion_veto:
            return
        try:
            if not event or not event.event_data:
                return
            data: SubscribeCompletionCheckEventData = event.event_data
            subscribe = data.subscribe
            mediainfo = data.mediainfo
            if subscribe is None:
                return
            if self._is_excluded(getattr(subscribe, "name", None)):
                return
            season = getattr(subscribe, "season", None)
            tmdbid = self._tmdb_id(subscribe)
            detail = self._season_detail(tmdbid, season)
            tmdb_total = len((detail or {}).get("episodes") or [])
            if tmdb_total > (getattr(subscribe, "total_episode", 0) or 0):
                # TMDB 已涨集且主程序本轮会自行跟踪总集数，无需否决
                logger.debug(f"[守卫] 《{getattr(subscribe, 'name', '?')}》TMDB 现 {tmdb_total} 集"
                             f">订阅 {getattr(subscribe, 'total_episode', 0)} 集，交主程序跟踪")
                self._append_guard_log(
                    "放行结项", subscribe,
                    reason=f"TMDB 现 {tmdb_total} 集>订阅 {getattr(subscribe, 'total_episode', 0)} 集，交主程序跟踪",
                    hit=False, extra={"tmdb_total": tmdb_total})
                return
            # 宽限期锚点用首播日：优先本季首播（季详情 first_air_date），退剧集首播
            first_air = (parse_date((detail or {}).get("first_air_date"))
                         or parse_date((self._series_detail(tmdbid) or {}).get("first_air_date")))
            premature, reason, judge = is_premature_completion(
                media_type=str(getattr(subscribe, "type", "") or ""),
                manual_total_episode=bool(getattr(subscribe, "manual_total_episode", False)),
                subscribe_created=parse_dt(getattr(subscribe, "date", None)),
                tmdb_status=self._series_status(tmdbid)
                            or (getattr(mediainfo, "status", None) if mediainfo else None),
                latest_episode_air_date=self._latest_air_date(detail),
                series_first_air_date=first_air,
                grace_days=self._grace_days,
                recent_ep_days=self._recent_ep_days,
            )
            if not premature:
                logger.debug(f"[守卫] 《{getattr(subscribe, 'name', '?')}》完成放行：{reason}")
                if not reason.startswith(NOISE_PASS_REASONS):
                    self._append_guard_log("放行结项", subscribe, reason=reason,
                                           hit=False, extra=judge)
                return
            if self._mode == "observe":
                logger.info(f"[守卫·观察] 《{getattr(subscribe, 'name', '?')}》"
                            f"(id={getattr(subscribe, 'id', '?')}) 疑似过早完成（观察模式未否决）：{reason}")
                self._append_guard_log("观察命中", subscribe, reason=reason,
                                       hit=True, extra=judge)
                return
            data.cancel = True
            data.source = PLUGIN_SOURCE
            data.reason = reason
            logger.info(f"[守卫] 已否决《{getattr(subscribe, 'name', '?')}》"
                        f"(id={getattr(subscribe, 'id', '?')}) 的提前结项：{reason}")
            self._append_guard_log("否决结项", subscribe, reason=reason, hit=True, extra=judge)
            try:
                self.post_message(
                    mtype=NotificationType.Subscribe,
                    title=f"《{getattr(subscribe, 'name', '?')}》订阅结项被守卫拦截",
                    text=f"{reason}\n订阅将继续跟踪，TMDB 集数更新后自动补齐缺集。",
                    username=self._notify_user or getattr(subscribe, "username", None))
            except Exception:
                pass
        except Exception as e:
            # 守卫异常绝不影响主流程
            logger.warning(f"[守卫] SubscribeCompletionCheck 处理异常（已忽略）：{e}")

    # ------------------------------------------------------------------
    # 实时保护·集数缓兵：precheck +1 抬高（兜底挂载点，默认关）
    # ------------------------------------------------------------------

    @eventmanager.register(ChainEventType.SubscribeEpisodesRefresh)
    def on_episodes_refresh(self, event: Event):
        if not (self._enabled and self._enable_refresh_raise and self._mode != "observe"):
            return
        try:
            data: SubscribeEpisodesRefreshEventData = event.event_data
            if not data or getattr(data, "scene", None) != "precheck":
                return
            sid = getattr(data, "subscribe_id", None)
            if not sid:
                return
            subscribe = SubscribeOper().get(sid)
            if subscribe is None or self._is_excluded(subscribe.name):
                return
            if bool(getattr(subscribe, "manual_total_episode", False)):
                return
            if not should_raise_total(current_total=data.current_total_episode,
                                      covered_max=covered_max_episode(subscribe)):
                return
            created = parse_dt(getattr(subscribe, "date", None))
            if not created:
                return
            # 宽限期锚点与结项急刹一致：max(订阅创建, 剧集首播)
            anchor = created
            first_air = parse_date((self._series_detail(self._tmdb_id(subscribe)) or {}).get("first_air_date"))
            if first_air:
                first_dt = datetime.datetime.combine(first_air, datetime.time.min)
                anchor = max(anchor, first_dt)
            if (datetime.datetime.now() - anchor).days > self._grace_days:
                return
            data.updated = True
            data.total_episode = data.current_total_episode + 1
            data.source = PLUGIN_SOURCE
            logger.info(f"[守卫] precheck 抬高《{subscribe.name}》总集数 "
                        f"{data.current_total_episode} -> {data.total_episode}（宽限防误完成）")
            self._append_guard_log("缓兵抬高", subscribe, hit=True,
                                   reason=f"总集数 {data.current_total_episode} -> {data.total_episode}（宽限防误完成）",
                                   extra={"anchor_age_days": (datetime.datetime.now() - anchor).days})
        except Exception as e:
            logger.warning(f"[守卫] SubscribeEpisodesRefresh 处理异常（已忽略）：{e}")

    # ------------------------------------------------------------------
    # 每日巡检已结项订阅
    # ------------------------------------------------------------------

    def _log_sweep(self, source: str, findings: List[dict]):
        """巡检结果落记录：1 条巡检概览 + 每缺口 1 条明细。"""
        names = "、".join(f"《{f['name']}》" for f in findings[:5]) or "无"
        self._append_guard_log(
            f"{source}巡检", None,
            hit=bool(findings),
            reason=f"发现 {len(findings)} 个疑似提前结项：{names}" if findings else "未发现提前结项",
            extra={"found": len(findings)})
        for f in findings:
            self._append_guard_log(
                "巡检缺口", None, hit=True,
                name=f.get("name"), season=f.get("season"),
                reason=f"结项时 {f['old_total']} 集 → TMDB 现 {f['new_total']} 集，"
                       f"缺 {len(f['missing'])} 集",
                extra={"old_total": f["old_total"], "new_total": f["new_total"],
                       "missing_count": len(f["missing"])})

    def _sweep_job(self):
        try:
            findings = self.sweep_once(now=datetime.datetime.now())
            self._log_sweep("每日", findings)
        except Exception as e:
            logger.warning(f"[守卫·巡检] 异常（已忽略）：{e}")
            return
        if not findings:
            logger.debug("[守卫·巡检] 近期待查订阅无集数增长")
            return
        for f in findings:
            logger.info(f"[守卫·巡检] 《{f['name']}》结项时 {f['old_total']} 集 → "
                        f"TMDB 现 {f['new_total']} 集（已播 {f.get('aired_total', f['new_total'])} 集），"
                        f"缺 {f['missing']}")
        # 同一缺口（历史 id + 缺失集完全一致）当天只通知一次，避免天天轰炸
        fresh = [f for f in findings if self._should_notify(f)]
        # 复活先执行，通知文案按真实结果写（复活成功/已有活跃订阅跳过/失败）
        outcomes: Dict[str, str] = {}
        if self._auto_resubscribe:
            for f in findings:
                outcomes[str(f["hist_id"])] = self._resubscribe(f)
        if not fresh:
            logger.info("[守卫·巡检] 缺口与已通知内容一致，跳过重复通知")
            return
        lines = [f"《{f['name']}》({f['year']}) S{f['season']}：结项时 {f['old_total']} 集 → "
                 f"现 {f['new_total']} 集（已播 {f.get('aired_total', f['new_total'])} 集），"
                 f"缺 {len(f['missing'])} 集"
                 f"（{'、'.join('E%02d' % e for e in f['missing'][:8])}"
                 f"{'…' if len(f['missing']) > 8 else ''}）" for f in fresh]
        tail = self._sweep_tail(fresh, outcomes)
        try:
            self.post_message(
                mtype=NotificationType.Plugin,
                title=f"订阅守卫巡检：{len(fresh)} 个订阅疑似提前结项",
                text="\n".join(lines) + tail,
                username=self._notify_user or None)
            self._mark_notified(fresh)
        except Exception as e:
            logger.warning(f"[守卫·巡检] 通知发送失败：{e}")

    # ------------------------------------------------------------------
    # 通知去重与文案（v3.1.0）
    # ------------------------------------------------------------------

    NOTIFY_STATE_KEY = "sweep_notify_state"

    def _notify_state(self) -> Dict[str, Any]:
        state = self.get_data(self.NOTIFY_STATE_KEY)
        return state if isinstance(state, dict) else {}

    def _should_notify(self, f: dict) -> bool:
        """同一缺口同一天只通知一次；缺失集集合变化（真的又涨了集）才再次通知。"""
        prev = self._notify_state().get(str(f.get("hist_id")))
        if not isinstance(prev, dict):
            return True
        if prev.get("date") != datetime.date.today().isoformat():
            return True
        return list(prev.get("missing") or []) != list(f.get("missing") or [])

    def _mark_notified(self, findings: List[dict]):
        try:
            state = self._notify_state()
            today = datetime.date.today().isoformat()
            cutoff = (datetime.date.today() - datetime.timedelta(days=60)).isoformat()
            state = {k: v for k, v in state.items()
                     if isinstance(v, dict) and (v.get("date") or "") >= cutoff}
            for f in findings:
                state[str(f.get("hist_id"))] = {
                    "date": today, "missing": list(f.get("missing") or []),
                    "name": f.get("name"), "season": f.get("season")}
            self.save_data(self.NOTIFY_STATE_KEY, state)
        except Exception as e:
            logger.debug(f"[守卫·巡检] 通知状态写入失败（已忽略）：{e}")

    def _sweep_tail(self, findings: List[dict], outcomes: Dict[str, str]) -> str:
        """按真实复活结果生成结尾文案，不再一律写"已自动重新订阅"。"""
        if not self._auto_resubscribe:
            return "\n\n可在 MP 重新订阅补齐，或开启自动复活。"
        revived, skipped, failed = [], [], []
        for f in findings:
            outcome = str(outcomes.get(str(f.get("hist_id")), "") or "")
            sub_id = outcome.split(":", 1)[1] if ":" in outcome else ""
            if outcome.startswith("revived"):
                revived.append(f"《{f['name']}》(id={sub_id})")
            elif outcome.startswith("skipped"):
                skipped.append(f"《{f['name']}》(id={sub_id})")
            elif outcome == "failed":
                failed.append(f"《{f['name']}》")
        parts = []
        if revived:
            parts.append("已自动重新订阅：" + "、".join(revived))
        if skipped:
            parts.append("已有活跃订阅，无需复活：" + "、".join(skipped))
        if failed:
            parts.append("复活失败，需人工处理：" + "、".join(failed))
        return ("\n\n" + "\n".join(parts)) if parts else ""

    def sweep_once(self, now: Optional[datetime.datetime] = None,
                   max_items: int = 200) -> List[dict]:
        """扫描近 _sweep_days 天完成的电视剧订阅历史，返回疑似提前结项清单。"""
        now = now or datetime.datetime.now()
        findings = []
        cutoff = now - datetime.timedelta(days=self._sweep_days)
        for item in self._list_finished_tv(count=max_items):
            try:
                if str(item.type or "") != "电视剧" or bool(getattr(item, "manual_total_episode", False)):
                    continue
                if self._is_excluded(item.name):
                    continue
                fin_time = parse_dt(item.date)
                if not fin_time or fin_time < cutoff:
                    continue
                item_tmdbid = self._tmdb_id(item)
                detail = self._season_detail(item_tmdbid, item.season)
                if not detail:
                    continue
                new_total = len(detail.get("episodes") or [])
                old_total = item.total_episode or 0
                if new_total <= old_total:
                    continue
                covered = covered_episodes(item)
                today = now.date()
                # 只统计「已播出」的集数：TMDB 季条目会把尚未播出的未来集数一起算进季集数，
                # 不过滤会把周更剧/综艺的待播集误报成"缺十几集"（2026-12 现在就出发 S4 实例）。
                aired: List[int] = []
                for ep in (detail.get("episodes") or []):
                    if not isinstance(ep, dict):
                        continue
                    number = ep.get("episode_number")
                    if not isinstance(number, int) or number <= 0:
                        continue
                    if self._sweep_aired_only:
                        air_date = parse_date(ep.get("air_date"))
                        if air_date and air_date > today:
                            continue
                    aired.append(number)
                missing = [e for e in aired if e not in covered]
                if not missing:
                    continue
                findings.append({
                    "hist_id": item.id, "name": item.name, "year": item.year,
                    "season": item.season, "tmdbid": item_tmdbid,
                    "old_total": old_total, "new_total": new_total,
                    "aired_total": len(aired),
                    "missing": missing, "username": item.username,
                })
            except Exception as e:
                logger.debug(f"[守卫·巡检] 单条处理失败 {getattr(item, 'name', '?')}: {e}")
        return findings

    @staticmethod
    def _list_finished_tv(count: int) -> List[Any]:
        """读订阅历史（V3 Oper 同步查询接口，替代 V2 的模型无会话调用）。"""
        try:
            from app.db.subscribehistory_oper import SubscribeHistoryOper
            from app.schemas.query import SubscriptionHistoryFilter, QueryPageRequest
            items, _ = SubscribeHistoryOper().query(
                SubscriptionHistoryFilter(media_types=[MediaType.TV.value]),
                QueryPageRequest(page=1, count=count))
            return list(items or [])
        except Exception as e:
            logger.warning(f"[守卫·巡检] 订阅历史读取失败：{e}")
            return []

    def _resubscribe(self, f: dict) -> str:
        """复活订阅；返回结果状态串：revived:<id> / skipped:<id> / failed / none。"""
        try:
            oper = SubscribeOper()
            try:
                existing = [s for s in oper.list_by_media_identity(
                    media_source=MediaSource.TMDB, media_id=str(f["tmdbid"]))
                    if getattr(s, "season", None) == f["season"]]
                if existing:
                    logger.info(f"[守卫·巡检] 《{f['name']}》已存在活跃订阅"
                                f"(id={existing[0].id})，跳过复活")
                    return f"skipped:{existing[0].id}"
            except Exception:
                pass
            mediainfo = MediaChain().recognize_media(
                media_source=MediaSource.TMDB, media_id=str(f["tmdbid"]),
                mtype=MediaType.TV)
            if not mediainfo:
                logger.warning(f"[守卫·巡检] TMDB 识别失败，跳过复活《{f['name']}》")
                return "failed"
            season = f["season"]
            # 对齐历史订阅口径：本季已下载集写入 note，避免重复下载
            subscribeid, msg = oper.add(
                mediainfo=mediainfo,
                season=season,
                username=f.get("username") or "admin",
                note=f"{PLUGIN_SOURCE} 自动复活",
            )
            logger.info(f"[守卫·巡检] 《{f['name']}》已复活订阅 id={subscribeid} msg={msg}")
            if subscribeid:
                self._append_guard_log("自动复活", None, hit=True,
                                       name=f.get("name"), season=f.get("season"),
                                       subscribe_id=subscribeid,
                                       reason=f"重建订阅 id={subscribeid}")
                return f"revived:{subscribeid}"
            return "failed"
        except Exception as e:
            logger.warning(f"[守卫·巡检] 复活《{f['name']}》失败：{e}")
            return "failed"

    # ------------------------------------------------------------------
    # 配置面板 / 命令
    # ------------------------------------------------------------------

    @staticmethod
    def _action_color(action: str, hit: Optional[bool]) -> str:
        if action == "否决结项":
            return "error"
        if action == "观察命中":
            return "warning"
        if action == "缓兵抬高":
            return "info"
        if action in ("巡检缺口", "每日巡检", "手动巡检") and hit:
            return "warning"
        if action == "自动复活":
            return "success"
        return "grey"

    def _guard_stats(self, logs: List[dict]) -> Dict[str, int]:
        today = datetime.date.today().strftime("%Y-%m-%d")
        stats = {"veto_today": 0, "observe_pending": 0, "gap_recent": 0}
        for item in logs:
            t = str(item.get("time") or "")
            action = item.get("action")
            if action == "否决结项" and t.startswith(today):
                stats["veto_today"] += 1
            elif action == "观察命中":
                stats["observe_pending"] += 1
            elif action == "巡检缺口":
                stats["gap_recent"] += 1
        return stats

    def get_page(self) -> List[dict]:
        """插件详情页：运行状态 + 统计 + 守卫处理记录（时间倒序）。"""
        logs = self._guard_logs()
        # 状态徽标
        if not self._enabled:
            state_badge, state_color = "● 未启用", "grey"
        elif self._mode == "observe":
            state_badge, state_color = f"◐ 观察模式（{self._intervention_text()}）", "warning"
        else:
            state_badge, state_color = f"● 生效模式（{self._intervention_text()}）", "success"
        stats = self._guard_stats(logs)

        def stat_card(title: str, value: int, color: str):
            return {
                'component': 'VCard',
                'props': {'variant': 'tonal', 'color': color, 'class': 'pa-3', 'flat': True},
                'content': [
                    {'component': 'div', 'text': title,
                     'props': {'class': 'text-caption'}},
                    {'component': 'div', 'text': str(value),
                     'props': {'class': 'text-h5 font-weight-bold'}}
                ]
            }

        rows = []
        for item in sorted(logs, key=lambda x: x.get("time") or "", reverse=True)[:100]:
            color = self._action_color(item.get("action") or "", item.get("hit"))
            cells = []
            for text, cls in (
                    (str(item.get("time") or ""), 'whitespace-nowrap break-keep text-high-emphasis'),
                    (f"《{item.get('name')}》S{item.get('season')}" if item.get("name") else "—", ''),
                    (str(item.get("action") or ""), f'--v-{color} text-{color} font-weight-medium'),
                    (f"订阅 {item.get('total_episode')} 集" if item.get("total_episode") else "—", ''),
                    (str(item.get("reason") or ""), ''),
            ):
                cells.append({
                    'component': 'td',
                    'props': {'class': f'text-sm ps-4 {cls}'.strip()},
                    'text': text
                })
            rows.append({'component': 'tr', 'props': {'class': 'text-sm'}, 'content': cells})

        if rows:
            table_content = [
                {
                    'component': 'thead',
                    'content': [
                        {'component': 'th', 'props': {'class': 'text-start ps-4'}, 'text': col}
                        for col in ("时间", "订阅", "动作", "当时总集数", "判定/详情")
                    ]
                },
                {'component': 'tbody', 'content': rows}
            ]
        else:
            table_content = []

        page = [
            {
                'component': 'VRow',
                'content': [
                    {
                        'component': 'VCol',
                        'props': {'cols': 12, 'md': 3},
                        'content': [
                            {'component': 'VAlert', 'props': {
                                'type': state_color, 'variant': 'tonal', 'density': 'compact'},
                             'text': state_badge}
                        ]
                    },
                    {'component': 'VCol', 'props': {'cols': 4, 'md': 3},
                     'content': [stat_card("今日拦截", stats["veto_today"], "error")]},
                    {'component': 'VCol', 'props': {'cols': 4, 'md': 3},
                     'content': [stat_card("观察待确认", stats["observe_pending"], "warning")]},
                    {'component': 'VCol', 'props': {'cols': 4, 'md': 3},
                     'content': [stat_card("近期巡检缺口", stats["gap_recent"], "info")]},
                ]
            },
            {
                'component': 'VRow',
                'content': [
                    {
                        'component': 'VCol',
                        'props': {'cols': 12},
                        'content': [
                            {
                                'component': 'VTable',
                                'props': {'hover': True},
                                'content': table_content or [
                                    {'component': 'tbody', 'content': [
                                        {'component': 'tr', 'content': [
                                            {'component': 'td',
                                             'props': {'class': 'text-center py-8 text-medium-emphasis'},
                                             'text': '暂无处理记录（守卫尚无结项判定/巡检动作）'}
                                        ]}
                                    ]}
                                ]
                            }
                        ]
                    }
                ]
            },
            {
                'component': 'VRow',
                'content': [
                    {
                        'component': 'VCol',
                        'props': {'cols': 12},
                        'content': [
                            {'component': 'VAlert', 'props': {
                                'type': 'info', 'variant': 'text', 'density': 'compact'},
                             'text': f"记录保留最近 {LOG_KEEP_DAYS} 天、最多 {LOG_KEEP_MAX} 条。"
                                     f"观察模式下\"观察命中\"= 本该拦截但未干预，确认无误后到配置切生效模式。"
                                     + (f" 上次巡检输出：{self._last_manual_report}" if self._last_manual_report else "")}
                        ]
                    }
                ]
            }
        ]
        return page

    def _intervention_text(self) -> str:
        if self._enable_completion_veto and self._enable_refresh_raise:
            return "急刹+缓兵"
        if self._enable_completion_veto:
            return "结项急刹"
        if self._enable_refresh_raise:
            return "集数缓兵"
        return "仅每日巡检"

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return [
            {
                'component': 'VForm',
                'content': [
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {'component': 'VSwitch', 'props': {
                                        'model': 'enabled', 'label': '启用插件'}}
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {'component': 'VSwitch', 'props': {
                                        'model': 'sweep_enable', 'label': '每日巡检（09:30）'}}
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {'component': 'VSwitch', 'props': {
                                        'model': 'auto_resubscribe',
                                        'label': '巡检缺口自动重新订阅',
                                        'hint': '默认关，仅通知',
                                        'persistent-hint': True}}
                                ]
                            },
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 6},
                                'content': [
                                    {'component': 'VSelect', 'props': {
                                        'model': 'enabled_mode',
                                        'label': '运行模式',
                                        'items': [
                                            {'title': '观察模式（只记日志不干预）', 'value': 'observe'},
                                            {'title': '生效模式（实际否决/抬高）', 'value': 'active'},
                                        ],
                                        'hint': '建议先观察 3 天，看日志确认判定正确后切生效',
                                        'persistent-hint': True}}
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 6},
                                'content': [
                                    {'component': 'VSelect', 'props': {
                                        'model': 'intervention',
                                        'label': '实时保护方式',
                                        'items': [
                                            {'title': '结项急刹（推荐：结项前一票否决）', 'value': 'veto'},
                                            {'title': '集数缓兵（完成判定前 +1 拖住）', 'value': 'raise'},
                                            {'title': '双保险（急刹+缓兵）', 'value': 'both'},
                                            {'title': '关闭实时保护（仅每日巡检）', 'value': 'none'},
                                        ],
                                        'persistent-hint': True}}
                                ]
                            },
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {'component': 'VTextField', 'props': {
                                        'model': 'grace_days', 'label': '宽限期（天）',
                                        'type': 'number',
                                        'hint': '从 max(订阅创建, 剧集首播) 起算的保护期'}}
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {'component': 'VTextField', 'props': {
                                        'model': 'recent_ep_days', 'label': '在播窗口（天）',
                                        'type': 'number'}}
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {'component': 'VTextField', 'props': {
                                        'model': 'sweep_days', 'label': '巡检回溯（天）',
                                        'type': 'number'}}
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {'component': 'VTextField', 'props': {
                                        'model': 'notify_user', 'label': '通知用户',
                                        'placeholder': '留空=订阅所属用户'}}
                                ]
                            },
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {'component': 'VSwitch', 'props': {
                                        'model': 'sweep_aired_only',
                                        'label': '只统计已播出集数'}}
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 9},
                                'content': [
                                    {'component': 'VAlert', 'props': {
                                        'type': 'info', 'variant': 'text',
                                        'text': '开启后巡检只把「已播出（air_date ≤ 今天）」的集记为缺口，'
                                                '避免把 TMDB 已排期未播的未来集误报成缺集。建议保持开启。'}}
                                ]
                            },
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {'component': 'VTextarea', 'props': {
                                        'model': 'exclude_keywords',
                                        'label': '排除关键词（每行一个剧名）'}}
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {'component': 'VAlert', 'props': {
                                        'type': 'info', 'variant': 'text',
                                        'text': '原理：周更剧刚开播时 TMDB 季集数常不全，订阅按旧集数下完即误结项。'
                                                '实时保护：在结项前识别疑似过早完成并阻止，订阅继续追更；'
                                                '每日巡检：回扫已结项订阅，集数上涨仍有缺口的通知/自动复活。要求 MP >= v2.15.0。'
                                                '立即巡检命令：/guardrun'}}
                                ]
                            }
                        ]
                    },
                ]
            }
        ], {
            "enabled": False,
            "enabled_mode": "observe",
            "intervention": "veto",
            "grace_days": 14,
            "recent_ep_days": 21,
            "sweep_enable": True,
            "sweep_days": 30,
            "auto_resubscribe": False,
            "notify_user": "",
            "exclude_keywords": "",
            "sweep_aired_only": True,
        }

    def get_command(self) -> List[Dict[str, Any]]:
        return [
            {
                "cmd": "/guardrun",
                "event": EventType.PluginAction,
                "desc": "订阅集数守卫：立即巡检一次",
                "category": "管理",
                "data": {"action": "subscribe_episode_guard_run"}
            }
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/logs",
                "endpoint": self.get_logs_api,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "获取订阅集数守卫处理记录（可选 limit，默认 100）",
            },
        ]

    def get_logs_api(self, limit: int = 100):
        try:
            limit = max(1, min(int(limit or 100), LOG_KEEP_MAX))
        except (TypeError, ValueError):
            limit = 100
        logs = sorted(self._guard_logs(), key=lambda x: x.get("time") or "", reverse=True)
        return {"count": len(logs), "logs": logs[:limit]}

    @eventmanager.register(EventType.PluginAction)
    def handle_command(self, event: Event):
        if not self._enabled or not event or not event.event_data:
            return
        try:
            event_data = event.event_data
            if event_data.get("action") != "subscribe_episode_guard_run":
                return
            channel = event_data.get("channel")
            username = event_data.get("username") or self._notify_user or None
            findings = self.sweep_once()
            self._log_sweep("手动", findings)
            if not findings:
                self.put_message(channel=channel, title="订阅守卫",
                                 text="手动巡检完成：未发现提前结项的订阅。",
                                 username=username)
                return
            text = "\n".join(
                f"《{f['name']}》S{f['season']}：{f['old_total']} → {f['new_total']} 集"
                f"（已播 {f.get('aired_total', f['new_total'])} 集），"
                f"缺 {len(f['missing'])} 集" for f in findings)
            self.put_message(channel=channel, title=f"订阅守卫巡检：{len(findings)} 个疑似提前结项",
                             text=text, username=username)
            if self._auto_resubscribe:
                for f in findings:
                    self._resubscribe(f)
        except Exception as e:
            logger.warning(f"[守卫] 命令处理异常：{e}")

    # 面板按钮可调用的公开方法
    def guard_run_now(self):
        self._sweep_job()
        return {"status": "ok"}

    def put_message(self, channel=None, title=None, text=None, username=None):
        """统一出口：有渠道回渠道，否则系统消息+站内通知。"""
        try:
            if channel:
                self.post_message(channel=channel, mtype=NotificationType.Plugin,
                                  title=title, text=text, username=username)
            else:
                self.post_message(mtype=NotificationType.Plugin,
                                  title=title, text=text, username=username)
        except Exception as e:
            logger.warning(f"[守卫] 消息发送失败：{e}")
