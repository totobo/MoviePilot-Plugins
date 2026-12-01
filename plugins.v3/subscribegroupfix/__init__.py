import json
import re
import time
from typing import Any, List, Dict, Optional, Tuple

from app.db.oper.downloadhistory import DownloadHistoryOper
from app.db.oper.site import SiteOper
from app.db.oper.subscribe import SubscribeOper
from app.plugins import _PluginBase
from app.schemas.types import EventType, MediaSource, MediaType, SystemConfigKey
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.media import build_media_key, resolve_media_identity


# ---------------------------------------------------------------------------
# 识别词还原纯函数（无 MP 运行时依赖，可独立单测）
# 背景：_meta.customization 是从"识别词替换后"的文本抠出的占位符（如 60帧），
# 而订阅 include 规则匹配的是种子"原始标题"（60FPS）。直接拼替换后文本会死规则。
# 路线① apply_words/词表反查：词目 RHS 字面 → LHS 正则回搜原始标题还原片段；
# 路线② 锚点差分：token 在替换后文本中的前后锚点 → 原始标题对应区间；
# 任何还原结果最终仍须过调用方的"原始标题自匹配闸门"，错误只会降级不会写死。
# ---------------------------------------------------------------------------

_REPLACE_SEP = " => "
# 替换词为纯字面才可反演（含正则元字符的 RHS 跳过）
_LITERAL_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff .]+$")


def parse_replace_pairs(words: List[str]) -> List[Tuple[str, str]]:
    """从识别词配置/apply_words 提取简单替换对 (LHS正则串, RHS字面)。"""
    pairs = []
    for w in words or []:
        if not isinstance(w, str) or w.startswith("#") or _REPLACE_SEP not in w:
            continue
        lhs, _, rhs = w.partition(_REPLACE_SEP)
        lhs, rhs = lhs.strip(), rhs.strip()
        # 复合词（含 && <> >>）跳过，防误解析
        if not lhs or not rhs or " && " in w or " <> " in w or " >> " in w:
            continue
        if not _LITERAL_RE.match(rhs):
            continue
        pairs.append((lhs, rhs))
    return pairs


def restore_customization_token(token: str, replaced_title: str,
                                raw_title: str,
                                pairs: List[Tuple[str, str]]) -> Optional[str]:
    """
    把替换后文本里抠出的占位符 token（如 '60帧'）还原为原始标题里的对应片段
    （如 '60FPS'）。还原不了返回 None（由调用方降级）。
    """
    if not token or not raw_title:
        return None
    # 已经是原文一部分：直接用（大小写不敏感匹配，字面即安全）
    if re.search(re.escape(token), raw_title, re.IGNORECASE):
        return token
    # 路线①：RHS 字面命中 token 的某段 → 用 LHS 正则回搜原始标题重建该段
    for lhs, rhs in pairs or []:
        try:
            pos = token.lower().find(rhs.lower())
            if pos < 0:
                continue
            m = re.search(lhs, raw_title, re.IGNORECASE)
            if not m:
                continue
            cand = token[:pos] + m.group(0) + token[pos + len(rhs):]
            if re.search(re.escape(cand), raw_title, re.IGNORECASE):
                return cand
        except re.error:
            continue
    # 路线②：锚点差分——token 在替换后文本中的左右邻接字串当锚，
    # 在原始标题里锚住中间捕获的就是原始片段（对多词连锁替换同样有效）。
    # 前提：词表中存在 RHS 是 token 的子串——证明该位置确实发生过替换，
    # 无此证据时不臆测（防止 replaced/raw 文本不同源时把无关片段当还原）。
    has_replace_evidence = any(rhs and rhs.lower() in token.lower()
                               for _, rhs in pairs or [])
    if replaced_title and has_replace_evidence:
        try:
            i = replaced_title.lower().find(token.lower())
        except Exception:
            i = -1
        if i >= 0:
            prefix = replaced_title[max(0, i - 8):i]
            suffix = replaced_title[i + len(token):i + len(token) + 8]
            if prefix or suffix:
                try:
                    anchor_pat = re.compile(
                        re.escape(prefix) + r"(.{1,40}?)" + re.escape(suffix),
                        re.IGNORECASE)
                    m = anchor_pat.search(raw_title)
                    if m:
                        cand = m.group(1).strip()
                        # 长度合理性：替换词与原文片段信息量相近，捕获远超 token
                        # 说明锚点在原始标题里对不齐（排版差异），拒绝假还原
                        if cand and len(cand) <= max(2 * len(token) + 8, 24):
                            return cand
                except re.error:
                    pass
    return None


def build_include_rule(fragments: List[str]) -> Optional[str]:
    """
    多片段 → 同现断言 (?=.*A)(?=.*B)（只要求同现不限词序，过滤器忽略大小写）。
    单片段直接用字面（与上游行为一致）。全部 re.escape，宁缺毋滥返回 None。
    """
    frags = [f for f in fragments if f]
    if not frags:
        return None
    try:
        escaped = [re.escape(f) for f in frags]
    except re.error:
        return None
    if len(escaped) == 1:
        return escaped[0]
    return "".join(f"(?=.*{e})" for e in escaped)


class SubscribeGroupFix(_PluginBase):
    # 插件名称
    plugin_name = "订阅规则自动填充(修复版)"
    # 插件描述
    plugin_desc = "基于 thsrite SubscribeGroup v3.0.0 二开修复（V3 媒体身份）：固化 include 先把识别词替换文本还原为种子原始片段（词表反查+锚点差分）再拼同现断言规则，自匹配校验杜绝死规则；多季剧固化去重按季区分。"
    # 插件图标
    plugin_icon = "teamwork.png"
    # 插件版本
    plugin_version = "3.0.0"
    # 插件作者
    plugin_author = "totobo"
    # 作者主页
    author_url = "https://github.com/totobo/MoviePilot-Plugins"
    # 插件配置项ID前缀
    plugin_config_prefix = "subscribegroupfix_"
    # 加载顺序
    plugin_order = 26
    # 可使用的用户级别
    auth_level = 2

    # 私有属性
    _enabled: bool = False
    _category: bool = False
    _clear = False
    _clear_handle = False
    _update_details = []
    _update_confs = None
    _subscribe_confs = {}
    _subscribeoper = None
    _downloadhistoryoper = None
    _siteoper = None

    def init_plugin(self, config: dict = None):
        self._downloadhistoryoper = DownloadHistoryOper()
        self._subscribeoper = SubscribeOper()
        self._siteoper = SiteOper()

        if config:
            self._enabled = config.get("enabled")
            self._category = config.get("category")
            self._clear = config.get("clear")
            self._clear_handle = config.get("clear_handle")
            self._update_details = config.get("update_details") or []
            self._update_confs = config.get("update_confs")

            if self._update_confs:
                active_sites = self._siteoper.list_active()
                for confs in str(self._update_confs).split("\n"):
                    category = None
                    resolution = None
                    quality = None
                    effect = None
                    include = None
                    exclude = None
                    savepath = None
                    sites = []
                    filter_groups = []
                    for conf in str(confs).split("#"):
                        if ":" in conf:
                            k = conf.split(":")[0]
                            v = ":".join(conf.split(":")[1:])
                            if k == "category":
                                category = v
                            if k == "resolution":
                                resolution = v
                            if k == "quality":
                                quality = v
                            if k == "effect":
                                effect = v
                            if k == "include":
                                include = v
                            if k == "exclude":
                                exclude = v
                            if k == "savepath":
                                savepath = v
                            if k == "sites":
                                for site_name in str(v).split(","):
                                    for active_site in active_sites:
                                        if str(site_name) == str(active_site.name):
                                            sites.append(active_site.id)
                                            break
                            if k == "filter_groups":
                                filter_groups = [filter_group for filter_group in str(v).split(",")]

                    if category:
                        for c in str(category).split(","):
                            self._subscribe_confs[c] = {
                                'resolution': resolution,
                                'quality': quality,
                                'effect': effect,
                                'include': include,
                                'exclude': exclude,
                                'savepath': savepath,
                                'sites': sites,
                                'filter_groups': filter_groups
                            }
                logger.info(f"获取到二级分类自定义配置 {len(self._subscribe_confs.keys())} 个")
            else:
                self._subscribe_confs = {}

            # 清理已处理历史
            if self._clear_handle:
                self.del_data(key="history_handle")

                self._clear_handle = False
                self.__update_config()
                logger.info("已处理历史清理完成")

            # 清理历史记录
            if self._clear:
                self.del_data(key="history")

                self._clear = False
                self.__update_config()
                logger.info("历史记录清理完成")

    def __update_config(self):
        self.update_config({
            "enabled": self._enabled,
            "category": self._category,
            "clear": self._clear,
            "clear_handle": self._clear_handle,
            "update_details": self._update_details,
            "update_confs": self._update_confs,
        })

    @eventmanager.register(EventType.SubscribeAdded)
    def subscribe_notice(self, event: Event = None):
        """
        添加订阅根据二级分类填充订阅
        """
        if not event:
            logger.error("订阅事件数据为空")
            return

        if not self._category:
            logger.error("二级分类自定义填充未开启")
            return

        if len(self._subscribe_confs.keys()) == 0:
            logger.error("插件未开启二级分类自定义填充")
            return

        if event:
            event_data = event.event_data
            if not event_data or not event_data.get("subscribe_id") or not event_data.get("mediainfo"):
                logger.error(f"订阅事件数据不完整 {event_data}")
                return

            sid = event_data.get("subscribe_id")
            media_payload = event_data.get("mediainfo") or {}
            category = media_payload.get("category")
            if not category:
                media_source, media_id = resolve_media_identity(media_payload)
                if not media_source or not media_id:
                    logger.error(f"订阅ID:{sid} 未获取到二级分类或有效媒体身份")
                    return
                try:
                    media_type = MediaType(media_payload.get("type"))
                except ValueError:
                    logger.error(f"订阅ID:{sid} 包含无法识别的媒体类型")
                    return
                media_info = self.chain.recognize_media(
                    mtype=media_type,
                    media_source=media_source,
                    media_id=media_id)
                logger.error(f"订阅ID:{sid} 未获取到二级分类，尝试通过媒体信息识别 {media_info}")
                if media_info and media_info.category:
                    category = media_info.category
                    logger.info(f"订阅ID:{sid} 二级分类:{category} 已通过媒体信息识别")
                else:
                    logger.error(f"订阅ID:{sid} 未获取到二级分类")
                    return

            if category not in self._subscribe_confs.keys():
                logger.error(f"订阅ID:{sid} 二级分类:{category} 未配置自定义规则")
                return

            # 查询订阅
            subscribe = self._subscribeoper.get(sid)

            # 二级分类自定义配置
            category_conf = self._subscribe_confs.get(category)

            logger.info(
                f"订阅记录:{subscribe.name} 二级分类:{category} 自定义配置:{category_conf}")

            update_dict = {}
            if category_conf.get('include'):
                update_dict['include'] = category_conf.get('include')
            if category_conf.get('exclude'):
                update_dict['exclude'] = category_conf.get('exclude')
            if category_conf.get('sites'):
                update_dict['sites'] = category_conf.get('sites')
            if category_conf.get('filter_groups'):
                update_dict['filter_groups'] = category_conf.get('filter_groups')
            if category_conf.get('resolution'):
                update_dict['resolution'] = self.__parse_pix(category_conf.get('resolution'))
            if category_conf.get('quality'):
                update_dict['quality'] = self.__parse_type(category_conf.get('quality'))
            if category_conf.get('effect'):
                update_dict['effect'] = self.__parse_effect(category_conf.get('effect'))
            if category_conf.get('savepath'):
                # 判断是否有变量{name}
                if '{name}' in category_conf.get('savepath'):
                    savepath = category_conf.get('savepath').replace('{name}', f"{subscribe.name} ({subscribe.year})")
                    update_dict['save_path'] = savepath
                else:
                    update_dict['save_path'] = category_conf.get('savepath')

            # 更新订阅自定义配置
            self._subscribeoper.update(sid, update_dict)
            logger.info(f"订阅记录:{subscribe.name} 填充成功\n{update_dict}")

            # 读取历史记录
            history = self.get_data('history') or []

            history.append({
                'name': subscribe.name,
                'type': f'二级分类自定义配置 {category}',
                'content': json.dumps(update_dict),
                "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time()))
            })
            # 保存历史
            self.save_data(key="history", value=history)

    @eventmanager.register(EventType.DownloadAdded)
    def download_notice(self, event: Event = None):
        """
        添加下载填充订阅制作组等信息
        """
        if not event:
            logger.error("下载事件数据为空")
            return

        if not self._enabled:
            # logger.error("种子下载自定义填充未开启")
            return

        if len(self._update_details) == 0:
            # logger.error("插件未开启更新填充内容")
            return

        if event:
            event_data = event.event_data
            if not event_data or not event_data.get("hash") or not event_data.get("context"):
                logger.error(f"下载事件数据不完整 {event_data}")
                return
            download_hash = event_data.get("hash")
            # 根据hash查询下载记录
            download_history = self._downloadhistoryoper.get_by_hash(download_hash)
            if not download_history:
                logger.warning(f"种子hash:{download_hash} 对应下载记录不存在")
                return

            media_source, media_id = resolve_media_identity(download_history)
            media_key = build_media_key(media_source, media_id)
            if not media_key:
                logger.warning(f"下载历史:{download_history.title} 缺少有效媒体身份")
                return

            history_handle: List[str] = self.get_data('history_handle') or []

            # [FIX subscribegroupfix] 去重键加入季号：上游只按媒体身份会让多季剧第二季不再固化
            handle_key = f"{download_history.type}:{media_key}:{download_history.seasons}"
            if handle_key in history_handle:
                logger.warning(f"下载历史:{download_history.title} 已处理过，不再重复处理")
                return

            if download_history.type != '电视剧':
                logger.warning(f"下载历史:{download_history.title} 不是电视剧，不进行官组填充")
                return

            season = None
            if download_history.seasons and re.fullmatch(r"S\d+", download_history.seasons):
                season = int(download_history.seasons[1:])

            # 根据统一媒体身份查询订阅，再按单季下载范围收窄
            subscribes = self._subscribeoper.list_by_media_identity(
                media_source=media_source, media_id=media_id)
            if season is not None:
                subscribes = [subscribe for subscribe in subscribes if subscribe.season == season]
            if not subscribes:
                logger.warning(f"下载历史:{download_history.title} {media_key} 对应订阅记录不存在")
                return

            logger.info(f"获取到媒体 {media_key} season {season} 订阅记录:{len(subscribes)} 个")

            for subscribe in subscribes:
                if subscribe.type != '电视剧':
                    logger.warning(f"订阅记录:{subscribe.name} 不是电视剧，不进行官组填充")
                    continue

                # 开始填充官组和站点
                context = event_data.get("context")
                _torrent = context.torrent_info
                _meta = context.meta_info

                # 填充数据
                update_dict = {}
                # 分辨率
                if "分辨率" in self._update_details and not subscribe.resolution:
                    resource_pix = _meta.resource_pix if _meta else None
                    if resource_pix:
                        resource_pix = self.__parse_pix(resource_pix)
                        if resource_pix:
                            update_dict['resolution'] = resource_pix
                        else:
                            logger.warning(f"订阅记录:{subscribe.name} 未获取到分辨率信息")
                # 资源质量
                if "资源质量" in self._update_details and not subscribe.quality:
                    resource_type = _meta.resource_type if _meta else None
                    if resource_type:
                        resource_type = self.__parse_type(resource_type)
                        if resource_type:
                            update_dict['quality'] = resource_type
                        else:
                            logger.warning(f"订阅记录:{subscribe.name} 未获取到资源质量信息")
                # 特效
                if "特效" in self._update_details and not subscribe.effect:
                    resource_effect = _meta.resource_effect if _meta else None
                    if resource_effect:
                        resource_effect = self.__parse_effect(resource_effect)
                        if resource_effect:
                            update_dict['effect'] = resource_effect
                        else:
                            logger.warning(f"订阅记录:{subscribe.name} 未获取到特效信息")
                # 制作组
                if "制作组" in self._update_details and not subscribe.include:
                    # 官组
                    resource_team = _meta.resource_team if _meta else None
                    customization = _meta.customization if _meta else None
                    raw_title = _torrent.title if _torrent else None
                    # [FIX subscribegroupfix v2.8.7-fix.3] customization 是识别词替换后文本抠出的
                    # 占位符（如"60帧"），规则匹配的却是种子原始标题（60FPS）。先尝试把 token
                    # 还原为原始片段（① apply_words/词表反查，② 锚点差分），再以"同现断言"
                    # 拼规则（不限词序）；最终仍过原始标题自匹配闸门，还原失败则降级为制作组。
                    fragments: List[str] = []
                    if customization:
                        tokens = [t for t in customization.split("@") if t]
                        if tokens and raw_title:
                            try:
                                pairs = parse_replace_pairs(
                                    (getattr(_meta, "apply_words", None) or [])
                                    + (self.systemconfig.get(SystemConfigKey.CustomIdentifiers) or []))
                            except Exception:
                                pairs = []
                            replaced_text = getattr(_meta, "org_string", None) or ""
                            for tk in tokens:
                                restored = restore_customization_token(
                                    tk, replaced_text, raw_title, pairs)
                                if restored:
                                    fragments.append(restored)
                                else:
                                    logger.info(f"订阅记录:{subscribe.name} 占位符 {tk} 无法还原为原始文本，将降级")
                    if resource_team:
                        fragments.append(resource_team)
                    candidate = build_include_rule(fragments)
                    if candidate:
                        # candidate 本身是正则，用 re.search 校验；非法正则同样降级
                        try:
                            if raw_title and re.search(candidate, raw_title, re.IGNORECASE):
                                update_dict['include'] = candidate
                            elif resource_team:
                                logger.warn(
                                    f"订阅记录:{subscribe.name} 固化规则 {candidate} 无法匹配原始种子名"
                                    f"（识别词替换错位），降级为制作组: {resource_team}")
                                update_dict['include'] = resource_team
                            else:
                                logger.warn(
                                    f"订阅记录:{subscribe.name} 固化规则 {candidate} 无法匹配原始种子名，放弃填充")
                        except re.error:
                            if resource_team:
                                logger.warn(f"订阅记录:{subscribe.name} 候选规则非法正则，降级为制作组: {resource_team}")
                                update_dict['include'] = resource_team
                # 站点
                if "站点" in self._update_details and (
                        not subscribe.sites or (subscribe.sites and len(subscribe.sites) == 0)):
                    # 站点 判断是否在订阅站点范围内
                    rss_sites = self.systemconfig.get(SystemConfigKey.RssSites) or []
                    if _torrent and _torrent.site and int(_torrent.site) in rss_sites:
                        update_dict['sites'] = [_torrent.site]

                if len(update_dict.keys()) == 0:
                    logger.info(f"订阅记录:{subscribe.name} 无需填充")
                    continue

                # 更新订阅记录
                self._subscribeoper.update(subscribe.id, update_dict)
                logger.info(f"订阅记录:{subscribe.name} 填充成功\n {update_dict}")

                # 读取历史记录
                history = self.get_data('history') or []
                history.append({
                    'name': subscribe.name,
                    'type': '种子下载自定义配置',
                    'content': json.dumps(update_dict),
                    "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time()))
                })
                # 保存历史
                self.save_data(key="history", value=history)

                # 保存已处理历史
                history_handle.append(handle_key)
                self.save_data('history_handle', history_handle)

    def __parse_pix(self, resource_pix):
        # 识别1080或者4k或720
        if re.match(r"1080[pi]|x1080", resource_pix, re.IGNORECASE):
            resource_pix = "1080[pi]|x1080"
            return resource_pix
        if re.match(r"4K|2160p|x2160", resource_pix, re.IGNORECASE):
            resource_pix = "4K|2160p|x2160"
            return resource_pix
        if re.match(r"720[pi]|x720", resource_pix, re.IGNORECASE):
            resource_pix = "720[pi]|x720"
            return resource_pix
        return resource_pix

    def __parse_type(self, resource_type):
        if re.match(r"Blu-?Ray.+VC-?1|Blu-?Ray.+AVC|UHD.+blu-?ray.+HEVC|MiniBD", resource_type, re.IGNORECASE):
            resource_type = "Blu-?Ray.+VC-?1|Blu-?Ray.+AVC|UHD.+blu-?ray.+HEVC|MiniBD"
        if re.match(r"Remux", resource_type, re.IGNORECASE):
            resource_type = "Remux"
        if re.match(r"Blu-?Ray", resource_type, re.IGNORECASE):
            resource_type = "Blu-?Ray"
        if re.match(r"UHD|UltraHD", resource_type, re.IGNORECASE):
            resource_type = "UHD|UltraHD"
        if re.match(r"WEB-?DL|WEB-?RIP", resource_type, re.IGNORECASE):
            resource_type = "WEB-?DL|WEB-?RIP"
        if re.match(r"HDTV", resource_type, re.IGNORECASE):
            resource_type = "HDTV"
        if re.match(r"[Hx].?265|HEVC", resource_type, re.IGNORECASE):
            resource_type = "[Hx].?265|HEVC"
        if re.match(r"[Hx].?264|AVC", resource_type, re.IGNORECASE):
            resource_type = "[Hx].?264|AVC"
        return resource_type

    def __parse_effect(self, resource_effect):
        if re.match(r"Dolby[\\s.]+Vision|DOVI|[\\s.]+DV[\\s.]+", resource_effect, re.IGNORECASE):
            resource_effect = "Dolby[\\s.]+Vision|DOVI|[\\s.]+DV[\\s.]+"
        if re.match(r"Dolby[\\s.]*\\+?Atmos|Atmos", resource_effect, re.IGNORECASE):
            resource_effect = "Dolby[\\s.]*\\+?Atmos|Atmos"
        if re.match(r"[\\s.]+HDR[\\s.]+|HDR10|HDR10\\+", resource_effect, re.IGNORECASE):
            resource_effect = "[\\s.]+HDR[\\s.]+|HDR10|HDR10\\+"
        if re.match(r"[\\s.]+SDR[\\s.]+", resource_effect, re.IGNORECASE):
            resource_effect = "[\\s.]+SDR[\\s.]+"
        return resource_effect

    def get_state(self) -> bool:
        return self._enabled or self._category

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        pass

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
        return [
            {
                'component': 'VForm',
                'content': [
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enabled',
                                            'label': '种子下载自定义填充',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'category',
                                            'label': '二级分类自定义填充',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'clear',
                                            'label': '清理历史记录',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'clear_handle',
                                            'label': '清理已处理记录',
                                        }
                                    }
                                ]
                            },
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'multiple': True,
                                            'chips': True,
                                            'model': 'update_details',
                                            'label': '种子下载填充内容',
                                            'items': [
                                                {
                                                    "title": "资源质量",
                                                    "vale": "资源质量"
                                                },
                                                {
                                                    "title": "分辨率",
                                                    "vale": "分辨率"
                                                },
                                                {
                                                    "title": "特效",
                                                    "vale": "特效"
                                                },
                                                {
                                                    "title": "制作组",
                                                    "vale": "制作组"
                                                },
                                                {
                                                    "title": "站点",
                                                    "vale": "站点"
                                                }
                                            ]
                                        }
                                    }
                                ]
                            },
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'update_confs',
                                            'label': '二级分类自定义填充',
                                            'rows': 3,
                                            'placeholder': 'category:日番#include:.*(CR.*简繁|简繁英).RLWeb|ADWeb.#sites:观众,红叶PT\n'
                                                           'category:港台剧,日韩剧#include:国粤'
                                        }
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
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'error',
                                            'variant': 'tonal',
                                            'text': '种子下载自定义填充：需要下载种子才会填充订阅属性，且不会覆盖原有属性！'
                                        }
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
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'text': '电视剧订阅未配置包含关键词、订阅站点等配置时，订阅或搜索下载后，'
                                                    '将下载种子的制作组、站点等信息填充到订阅信息中，以保证后续订阅资源的统一性。'
                                                    '（订阅新出的电视剧效果更佳。）'
                                        }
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
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'error',
                                            'variant': 'tonal',
                                            'text': '二级分类自定义填充：添加订阅才会填充订阅属性，会强制覆盖！用于根据二级分类自定义订阅规则，具体属性明细请查看电视剧订阅设置页面。'
                                        }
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
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'text': 'category:二级分类名称（多个分类名称逗号拼接）,resolution:分辨率,quality:质量,effect:特效,include:包含关键词,'
                                                    'exclude:排除关键词,sites:站点名称（多个站点用逗号拼接）,filter_groups:优先级规则组（多个规则组名称用逗号拼接）,savepath:保存路径/{name}（{name}为当前订阅的名称和年份）。'
                                                    'category必填，多组属性用#分割。例如category:动漫#resolution:1080p'
                                                    '（添加的动漫订阅，指定分辨率为1080p）。'
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ], {
            "enabled": False,
            "category": False,
            "clear": False,
            "clear_handle": False,
            "update_details": [],
            "update_confs": "",
        }

    def get_page(self) -> List[dict]:
        historys = self.get_data('history')
        if not historys:
            return [
                {
                    'component': 'div',
                    'text': '暂无数据',
                    'props': {
                        'class': 'text-center',
                    }
                }
            ]

        if not isinstance(historys, list):
            historys = [historys]

        # 按照时间倒序
        historys = sorted(historys, key=lambda x: x.get("time") or 0, reverse=True)

        contens = [
            {
                'component': 'tr',
                'props': {
                    'class': 'text-sm'
                },
                'content': [
                    {
                        'component': 'td',
                        'props': {
                            'class': 'whitespace-nowrap break-keep text-high-emphasis'
                        },
                        'text': history.get("time")
                    },
                    {
                        'component': 'td',
                        'text': history.get("name")
                    },
                    {
                        'component': 'td',
                        'text': history.get("type")
                    },
                    {
                        'component': 'td',
                        'text': history.get("content").encode('utf-8').decode('unicode_escape') if history.get(
                            "content") else ''
                    }
                ]
            } for history in historys
        ]

        # 拼装页面
        return [
            {
                'component': 'VRow',
                'content': [
                    {
                        'component': 'VCol',
                        'props': {
                            'cols': 12,
                        },
                        'content': [
                            {
                                'component': 'VTable',
                                'props': {
                                    'hover': True
                                },
                                'content': [
                                    {
                                        'component': 'thead',
                                        'content': [
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': '执行时间'
                                            },
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': '订阅名称'
                                            },
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': '更新类型'
                                            },
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': '更新内容'
                                            },
                                        ]
                                    },
                                    {
                                        'component': 'tbody',
                                        'content': contens
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ]

    def stop_service(self):
        """
        退出插件
        """
        pass
