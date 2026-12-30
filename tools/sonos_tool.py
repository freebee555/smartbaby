from __future__ import annotations

import asyncio
import difflib
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from tools.base import BaseTool, RiskLevel, ToolResult

logger = logging.getLogger(__name__)

_TRANSPORT_STATE_ZH: dict[str, str] = {
    "PLAYING": "正在播放",
    "PAUSED_PLAYBACK": "已暂停",
    "STOPPED": "已停止",
    "TRANSITIONING": "正在缓冲",
}

_PLAY_MODE_ZH: dict[str, str] = {
    "NORMAL": "顺序播放",
    "SHUFFLE": "随机循环",
    "SHUFFLE_NOREPEAT": "随机播放",
    "REPEAT_ALL": "列表循环",
    "REPEAT_ONE": "单曲循环",
}

_STREAM_URI_PREFIXES = (
    "x-sonosapi-stream:",
    "x-sonosapi-radio:",
    "x-sonosapi-hls:",
    "x-rincon-mp3radio:",
    "aac:",
    "http://",
    "https://",
)

# Known Sonos Music Service IDs observed in local system
_SID_TO_SOURCE: dict[str, str] = {
    "204": "apple_music",
    "165": "netease",
    "23": "qq_music",
}

_SOURCE_LABEL_ZH: dict[str, str] = {
    "sonos_playlist": "Sonos播放列表",
    "apple_music": "Apple Music",
    "netease": "网易云音乐",
    "qq_music": "QQ音乐",
    "favorite_other": "云端收藏夹",
    "local_nas": "本地NAS曲库",
}

# Default priority when caller does not specify a source:
# Sonos 播放列表 > 云端收藏夹 (Apple Music > 网易云 > QQ音乐 > 其他) > 本地 NAS
_DEFAULT_CATALOG_PRIORITY: tuple[str, ...] = (
    "sonos_playlist",
    "apple_music",
    "netease",
    "qq_music",
    "favorite_other",
)

_FAVORITES_PRIORITY: tuple[str, ...] = (
    "apple_music",
    "netease",
    "qq_music",
    "favorite_other",
)


# Built-in Chinese -> English classical/artist keyword aliases so matching works even if LLM passes Chinese
_CN_EN_MUSIC_ALIASES: dict[str, tuple[str, ...]] = {
    "巴赫": ("bach",),
    "贝多芬": ("beethoven",),
    "莫扎特": ("mozart",),
    "肖邦": ("chopin",),
    "维瓦尔第": ("vivaldi",),
    "四季": ("four seasons", "vivaldi"),
    "胡桃夹子": ("nutcracker",),
    "宫崎骏": ("ghibli", "miyazaki"),
    "吉卜力": ("ghibli",),
    "恩雅": ("enya",),
    "爵士": ("jazz",),
    "咖啡": ("coffee", "cafe"),
    "法语": ("french",),
    "法国": ("french",),
    "权力的游戏": ("game of thrones",),
    "权游": ("game of thrones",),
    "私人电台": ("private fm",),
    "吉他": ("guitar",),
    "钢琴": ("piano",),
}


@dataclass
class CatalogEntry:
    title: str
    source: str  # sonos_playlist | apple_music | netease | qq_music | favorite_other
    item: Any


class SonosTool(BaseTool):
    """Adapter 1: Sonos / SoCo playback, multi-source playlists/favorites/NAS search, timer, grouping & ducking."""

    name = "sonos_control"
    description = (
        "控制家中 Sonos 音箱：播放、暂停、切歌、调节音量、静音、查当前曲目状态、"
        "按来源或自动优先级播放音乐（Sonos播放列表 > 云端收藏夹[Apple Music > 网易云 > QQ音乐] > 本地NAS曲库）、"
        "设置或取消睡眠定时、多房间编组/全屋同步/取消联动、切换循环或随机模式。"
    )
    default_risk = RiskLevel.LOW

    def __init__(self, rooms_config: dict[str, Any]) -> None:
        self.rooms_config = rooms_config
        self._ducked_volumes: dict[str, int] = {}
        self._skip_restore_rooms: set[str] = set()
        self._speakers_cache: dict[str, Any] = {}
        self._last_discover_ts: float = 0.0
        self._playlists_cache: list[CatalogEntry] = []
        self._favorites_cache: list[CatalogEntry] = []
        self._last_catalog_ts: float = 0.0

    def _friendly_name(self, player_name: str) -> str:
        for cfg in self.rooms_config.values():
            if cfg.get("sonos_player") == player_name and cfg.get("name"):
                return f"{cfg['name']}音箱"
        cleaned = player_name.removeprefix("sonos-").removeprefix("Sonos-").strip()
        if not cleaned:
            return "音箱"
        return cleaned if cleaned.endswith("音箱") else f"{cleaned}音箱"

    @staticmethod
    def _detect_favorite_source(fav: Any) -> str:
        ref = getattr(fav, "reference", None) or fav
        uri = ""
        try:
            uri = ref.get_uri() or fav.get_uri() or ""
        except Exception:
            uri = ""
        m = re.search(r"sid=(\d+)", uri)
        if m:
            return _SID_TO_SOURCE.get(m.group(1), "favorite_other")
        return "favorite_other"

    def _catalog_hint(self) -> str:
        parts: list[str] = []
        if self._playlists_cache:
            pls = " | ".join(e.title for e in self._playlists_cache[:80])
            parts.append(f"[Sonos播放列表] {pls}")
        for src in _FAVORITES_PRIORITY:
            titles = [e.title for e in self._favorites_cache if e.source == src]
            if titles:
                parts.append(f"[{_SOURCE_LABEL_ZH[src]}] " + " | ".join(titles[:60]))
        if not parts:
            return "要播放的歌单、收藏夹、专辑、歌手或歌曲名称。"
        return (
            "要播放的歌单/收藏夹/本地曲库检索词。"
            "若匹配以下列表中的英文标题，请直接传入对应的精确英文标题（如“Apple Music 巴赫”传 'Slow Bach - 15 Piano Songs to Heal Your Heart'）；"
            "若用户要求播本地曲库歌曲/歌手/专辑则直接传中文或英文关键词："
            + " ； ".join(parts)
        )

    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "play",
                        "pause",
                        "next",
                        "previous",
                        "volume_up",
                        "volume_down",
                        "set_volume",
                        "mute",
                        "unmute",
                        "status",
                        "list_favorites",
                        "play_music",
                        "play_favorite",
                        "set_sleep_timer",
                        "group_all",
                        "group_join",
                        "ungroup",
                        "set_play_mode",
                    ],
                },
                "room": {
                    "type": "string",
                    "description": "目标房间名（如 客厅、卧室），缺省时默认使用当前唤醒房间",
                },
                "target_room": {
                    "type": "string",
                    "description": "仅用于 group_join：要加入同步的主控房间名（例如把卧室加入客厅，则 room=卧室, target_room=客厅）",
                },
                "volume": {"type": "integer", "minimum": 0, "maximum": 100},
                "step": {"type": "integer", "minimum": 1, "maximum": 30},
                "query": {
                    "type": "string",
                    "description": self._catalog_hint(),
                },
                "favorite_name": {
                    "type": "string",
                    "description": "query 的兼容别名，可传要播放的歌单或收藏夹名称",
                },
                "source": {
                    "type": "string",
                    "enum": [
                        "auto",
                        "sonos_playlist",
                        "favorites",
                        "apple_music",
                        "netease",
                        "qq_music",
                        "local_nas",
                    ],
                    "description": (
                        "音源过滤：用户未指定平台时传 auto（自动按 Sonos播放列表 > Apple Music > 网易云 > QQ音乐 > 本地NAS 顺序匹配）；"
                        "用户明确指定“Sonos播放列表/本地播放列表”传 sonos_playlist；"
                        "指定“收藏夹”传 favorites；指定“Apple Music/苹果音乐”传 apple_music；"
                        "指定“网易云”传 netease；指定“QQ音乐”传 qq_music；指定“本地曲库/NAS/本地音乐”传 local_nas。"
                    ),
                },
                "minutes": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 720,
                    "description": "睡眠定时分钟数；传 0 表示取消睡眠定时",
                },
                "play_mode": {
                    "type": "string",
                    "enum": ["NORMAL", "SHUFFLE", "SHUFFLE_NOREPEAT", "REPEAT_ALL", "REPEAT_ONE"],
                    "description": "播放循环/随机模式",
                },
            },
            "required": ["action"],
        }

    def _discover_sync(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and self._speakers_cache and (now - self._last_discover_ts) < 120.0:
            return self._speakers_cache
        try:
            import soco

            found = soco.discover(timeout=3) or set()
            mapping: dict[str, Any] = {}
            for sp in found:
                try:
                    mapping[sp.player_name] = sp
                except Exception:
                    continue
            if mapping:
                self._speakers_cache = mapping
                self._last_discover_ts = now
                logger.info("Discovered Sonos speakers: %s", list(mapping.keys()))
        except Exception as exc:
            logger.warning("Sonos discovery failed: %s", exc)
        return self._speakers_cache

    def _refresh_catalog_sync(self, sp: Any | None = None, force: bool = False) -> tuple[list[CatalogEntry], list[CatalogEntry]]:
        now = time.monotonic()
        if (
            not force
            and (self._playlists_cache or self._favorites_cache)
            and (now - self._last_catalog_ts) < 300.0
        ):
            return self._playlists_cache, self._favorites_cache

        target = sp
        if target is None:
            speakers = self._discover_sync()
            target = next(iter(speakers.values()), None)
        if target is None:
            return self._playlists_cache, self._favorites_cache

        updated = False
        try:
            raw_pls = list(target.get_sonos_playlists(max_items=200))
            self._playlists_cache = [
                CatalogEntry(title=str(getattr(p, "title", "")), source="sonos_playlist", item=p)
                for p in raw_pls
                if getattr(p, "title", None)
            ]
            updated = True
        except Exception as exc:
            logger.warning("Failed to fetch Sonos playlists: %s", exc)

        try:
            raw_favs = list(target.music_library.get_sonos_favorites(max_items=200))
            self._favorites_cache = [
                CatalogEntry(
                    title=str(getattr(f, "title", "")),
                    source=self._detect_favorite_source(f),
                    item=f,
                )
                for f in raw_favs
                if getattr(f, "title", None)
            ]
            updated = True
        except Exception as exc:
            logger.warning("Failed to fetch Sonos favorites: %s", exc)

        if updated:
            self._last_catalog_ts = now
            logger.info(
                "Cached Sonos catalog: %d playlists, %d favorites",
                len(self._playlists_cache),
                len(self._favorites_cache),
            )
        return self._playlists_cache, self._favorites_cache

    async def warmup(self) -> None:
        """Pre-discover Sonos speakers and cache playlists + favorites at Hub startup."""

        def _warm() -> None:
            speakers = self._discover_sync(force=True)
            first = next(iter(speakers.values()), None)
            if first is not None:
                self._refresh_catalog_sync(first, force=True)

        await asyncio.to_thread(_warm)

    def has_favorites(self) -> bool:
        return bool(self._playlists_cache or self._favorites_cache)

    async def list_favorites(self) -> list[str]:
        _, favs = await asyncio.to_thread(self._refresh_catalog_sync, None, True)
        return [e.title for e in favs]

    async def list_catalog(self) -> dict[str, Any]:
        pls, favs = await asyncio.to_thread(self._refresh_catalog_sync, None, True)
        grouped_favs: dict[str, list[str]] = {}
        for e in favs:
            grouped_favs.setdefault(e.source, []).append(e.title)
        return {
            "sonos_playlists": [e.title for e in pls],
            "favorites_by_source": grouped_favs,
        }

    def _entries_for_source(self, source: str) -> list[tuple[str, list[CatalogEntry]]]:
        """Return ordered (source_key, entries) buckets according to priority."""
        buckets: dict[str, list[CatalogEntry]] = {
            "sonos_playlist": self._playlists_cache,
            "apple_music": [e for e in self._favorites_cache if e.source == "apple_music"],
            "netease": [e for e in self._favorites_cache if e.source == "netease"],
            "qq_music": [e for e in self._favorites_cache if e.source == "qq_music"],
            "favorite_other": [e for e in self._favorites_cache if e.source == "favorite_other"],
        }
        if source == "auto":
            return [(k, buckets[k]) for k in _DEFAULT_CATALOG_PRIORITY if buckets[k]]
        if source == "favorites":
            return [(k, buckets[k]) for k in _FAVORITES_PRIORITY if buckets[k]]
        if source in buckets:
            return [(source, buckets[source])] if buckets[source] else []
        return []

    def _match_catalog_entry(self, query: str, source: str, sp: Any) -> CatalogEntry | None:
        self._refresh_catalog_sync(sp)
        buckets = self._entries_for_source(source)
        if not buckets:
            self._refresh_catalog_sync(sp, force=True)
            buckets = self._entries_for_source(source)
        if not buckets:
            return None

        q = query.strip().lower()
        if not q:
            return None

        # Expand common Chinese music keywords to English equivalents for cross-language matching
        search_terms = [q]
        for cn, en_list in _CN_EN_MUSIC_ALIASES.items():
            if cn in q:
                search_terms.extend(en_list)

        # Pass 1: exact case-insensitive match in strict source priority order
        for _, entries in buckets:
            for e in entries:
                if e.title.lower() == q:
                    return e

        # Pass 2: substring match in strict source priority order (original + CN->EN expanded terms)
        for term in search_terms:
            for _, entries in buckets:
                for e in entries:
                    tl = e.title.lower()
                    if term in tl or tl in term:
                        return e

        # Pass 3: token overlap / fuzzy match in strict source priority order
        q_tokens = [tok for tok in re.split(r"[\s_\-—:：()（）《》\[\]【】/]+", q) if len(tok) >= 2]
        if q_tokens:
            for _, entries in buckets:
                best: tuple[int, CatalogEntry] | None = None
                for e in entries:
                    tl = e.title.lower()
                    score = sum(1 for tok in q_tokens if tok in tl)
                    if score > 0 and (best is None or score > best[0]):
                        best = (score, e)
                if best is not None:
                    return best[1]

        for _, entries in buckets:
            lower_map = {e.title.lower(): e for e in entries}
            matches = difflib.get_close_matches(q, list(lower_map.keys()), n=1, cutoff=0.4)
            if matches:
                return lower_map[matches[0]]
        return None

    @staticmethod
    def _play_favorite_on_coordinator(coord: Any, fav: Any) -> None:
        target = getattr(fav, "reference", None) or fav
        uri = ""
        try:
            uri = target.get_uri() or fav.get_uri() or ""
        except Exception:
            uri = ""

        meta = str(getattr(fav, "resource_meta_data", "") or "")
        if not meta:
            try:
                from soco.data_structures import to_didl_string

                meta = to_didl_string(target)
            except Exception:
                meta = ""

        target_type = type(target).__name__
        if target_type == "DidlAudioBroadcast" or any(
            uri.startswith(prefix) for prefix in _STREAM_URI_PREFIXES
        ):
            coord.play_uri(uri=uri, meta=meta, title=str(getattr(fav, "title", "")))
            return

        try:
            coord.clear_queue()
            index = coord.add_to_queue(target)
            coord.play_from_queue(index)
        except Exception:
            if not uri:
                raise
            coord.play_uri(uri=uri, meta=meta, title=str(getattr(fav, "title", "")))

    @staticmethod
    def _play_sonos_playlist_on_coordinator(coord: Any, playlist: Any) -> None:
        coord.clear_queue()
        index = coord.add_to_queue(playlist)
        coord.play_from_queue(index)

    @staticmethod
    def _search_and_play_local_nas(coord: Any, query: str) -> str | None:
        """Search local NAS Music Library (playlists -> albums -> artists -> tracks) and start playback."""
        q = query.strip()
        if not q:
            return None

        # 1. Local .m3u playlists
        try:
            pls = list(coord.music_library.get_playlists(search_term=q, max_items=5))
            if pls:
                coord.clear_queue()
                idx = coord.add_to_queue(pls[0])
                coord.play_from_queue(idx)
                return f"本地播放列表《{pls[0].title}》"
        except Exception:
            pass

        # 2. Local albums
        try:
            albums = list(coord.music_library.get_albums(search_term=q, max_items=5))
            if albums:
                coord.clear_queue()
                idx = coord.add_to_queue(albums[0])
                coord.play_from_queue(idx)
                return f"本地专辑《{albums[0].title}》"
        except Exception:
            pass

        # 3. Local artists
        try:
            artists = list(coord.music_library.get_artists(search_term=q, max_items=5))
            if artists:
                coord.clear_queue()
                idx = coord.add_to_queue(artists[0])
                coord.play_from_queue(idx)
                return f"本地歌手 {artists[0].title} 的作品"
        except Exception:
            pass

        # 4. Local tracks (queue up to 25 matching tracks)
        try:
            tracks = list(coord.music_library.get_tracks(search_term=q, max_items=25))
            if tracks:
                coord.clear_queue()
                first_idx = coord.add_to_queue(tracks[0])
                for tr in tracks[1:]:
                    try:
                        coord.add_to_queue(tr)
                    except Exception:
                        break
                coord.play_from_queue(first_idx)
                return f"本地曲目《{tracks[0].title}》等{len(tracks)}首"
        except Exception:
            pass

        return None

    def _match_candidates(self, candidates: list[str], speakers: dict[str, Any]) -> Any | None:
        normalized: list[str] = []
        for raw in candidates:
            c = raw.strip()
            if not c:
                continue
            normalized.append(c)
            stripped = c.removesuffix("音箱").removesuffix("的").strip()
            if stripped and stripped != c:
                normalized.append(stripped)
            for rid, cfg in self.rooms_config.items():
                rname = str(cfg.get("name", ""))
                rplayer = str(cfg.get("sonos_player", ""))
                if stripped in (rid, rname, rplayer) or c in (rid, rname, rplayer):
                    if rplayer:
                        normalized.append(rplayer)
                    if rname:
                        normalized.append(rname)

        for cand in normalized:
            if cand in speakers:
                return speakers[cand]
        for cand in normalized:
            for name, sp in speakers.items():
                if cand and (cand in name or name in cand):
                    return sp
        return None

    def _resolve_speaker_sync(self, room_or_id: str | None, source_room: str) -> Any | None:
        speakers = self._discover_sync()
        if not speakers:
            speakers = self._discover_sync(force=True)
        if not speakers:
            return None

        if room_or_id and str(room_or_id).strip():
            return self._match_candidates([str(room_or_id)], speakers)

        matched = self._match_candidates([source_room], speakers)
        if matched is not None:
            return matched
        if len(speakers) == 1:
            return next(iter(speakers.values()))
        return None

    async def list_speakers(self) -> list[dict[str, Any]]:
        def _inspect() -> list[dict[str, Any]]:
            speakers = self._discover_sync(force=True)
            items = []
            for name, sp in speakers.items():
                try:
                    coord = sp.group.coordinator if sp.group else sp
                    info = coord.get_current_transport_info()
                    state = info.get("current_transport_state", "UNKNOWN")
                    vol = int(sp.volume)
                    muted = bool(sp.mute)
                    timer = coord.get_sleep_timer()
                    group_members = [m.player_name for m in sp.group.members] if sp.group else [name]
                except Exception:
                    state, vol, muted, timer, group_members = "UNKNOWN", -1, False, None, [name]
                items.append(
                    {
                        "name": name,
                        "friendly_name": self._friendly_name(name),
                        "ip": getattr(sp, "ip_address", ""),
                        "state": state,
                        "volume": vol,
                        "mute": muted,
                        "sleep_timer_sec": timer,
                        "group": group_members,
                    }
                )
            return items

        return await asyncio.to_thread(_inspect)

    async def duck_room(self, room_id: str, duck_volume: int = 15) -> bool:
        """Temporarily lower room Sonos volume when wake word fires while music is playing."""

        def _duck() -> bool:
            sp = self._resolve_speaker_sync(None, room_id)
            if sp is None:
                return False
            try:
                coord = sp.group.coordinator if sp.group else sp
                state = coord.get_current_transport_info().get("current_transport_state", "")
                if state != "PLAYING":
                    return False
                current_vol = int(sp.volume)
                if current_vol <= duck_volume:
                    return False
                self._ducked_volumes.setdefault(room_id, current_vol)
                self._skip_restore_rooms.discard(room_id)
                sp.volume = duck_volume
                logger.info(
                    "Ducked Sonos '%s' volume %d -> %d (room=%s)",
                    sp.player_name,
                    current_vol,
                    duck_volume,
                    room_id,
                )
                return True
            except Exception as exc:
                logger.warning("Sonos duck failed for room=%s: %s", room_id, exc)
                return False

        return await asyncio.to_thread(_duck)

    async def restore_room(self, room_id: str) -> bool:
        """Restore previously ducked volume unless user explicitly changed volume/playback."""
        saved_vol = self._ducked_volumes.pop(room_id, None)
        if room_id in self._skip_restore_rooms:
            self._skip_restore_rooms.discard(room_id)
            return False
        if saved_vol is None:
            return False

        def _restore() -> bool:
            sp = self._resolve_speaker_sync(None, room_id)
            if sp is None:
                return False
            try:
                sp.volume = saved_vol
                logger.info("Restored Sonos '%s' volume to %d", sp.player_name, saved_vol)
                return True
            except Exception as exc:
                logger.warning("Sonos restore failed for room=%s: %s", room_id, exc)
                return False

        return await asyncio.to_thread(_restore)

    async def execute(self, arguments: dict[str, Any], source_room: str) -> ToolResult:
        action = str(arguments.get("action", "")).strip()
        room = arguments.get("room")
        target_room = arguments.get("target_room")
        volume = arguments.get("volume")
        step = int(arguments.get("step", 10))
        query = str(arguments.get("query") or arguments.get("favorite_name") or "").strip()
        source = str(arguments.get("source") or "auto").strip().lower()
        minutes = arguments.get("minutes")
        play_mode = str(arguments.get("play_mode") or "").strip().upper()

        def _run() -> ToolResult:
            sp = self._resolve_speaker_sync(room, source_room)
            if sp is None:
                return ToolResult(ok=False, reply_text="没有找到可用的 Sonos 音箱。")

            coord = sp.group.coordinator if sp.group else sp
            label = self._friendly_name(sp.player_name)

            if action == "play":
                coord.play()
                return ToolResult(ok=True, reply_text=f"已继续播放{label}的音乐。")
            if action == "pause":
                cur_state = coord.get_current_transport_info().get("current_transport_state", "")
                if cur_state in ("PAUSED_PLAYBACK", "STOPPED"):
                    return ToolResult(ok=True, reply_text=f"{label}已经处于暂停状态。")
                coord.pause()
                return ToolResult(ok=True, reply_text=f"已暂停{label}播放。")
            if action == "next":
                coord.next()
                return ToolResult(ok=True, reply_text="已切换到下一首。")
            if action == "previous":
                coord.previous()
                return ToolResult(ok=True, reply_text="已切换到上一首。")
            if action == "volume_up":
                base = self._ducked_volumes.get(source_room, int(sp.volume))
                new_vol = min(100, base + step)
                sp.volume = new_vol
                self._skip_restore_rooms.add(source_room)
                return ToolResult(ok=True, reply_text=f"已将{label}音量调到百分之{new_vol}。")
            if action == "volume_down":
                base = self._ducked_volumes.get(source_room, int(sp.volume))
                new_vol = max(0, base - step)
                sp.volume = new_vol
                self._skip_restore_rooms.add(source_room)
                return ToolResult(ok=True, reply_text=f"已将{label}音量调到百分之{new_vol}。")
            if action == "set_volume":
                if volume is None:
                    return ToolResult(ok=False, reply_text="请告诉我需要调到多少音量。")
                new_vol = max(0, min(100, int(volume)))
                sp.volume = new_vol
                self._skip_restore_rooms.add(source_room)
                return ToolResult(ok=True, reply_text=f"已将{label}音量设为百分之{new_vol}。")
            if action == "mute":
                sp.mute = True
                self._skip_restore_rooms.add(source_room)
                return ToolResult(ok=True, reply_text=f"已将{label}静音。")
            if action == "unmute":
                sp.mute = False
                return ToolResult(ok=True, reply_text=f"已取消{label}静音。")
            if action == "status":
                info = coord.get_current_transport_info()
                track = coord.get_current_track_info()
                raw_state = info.get("current_transport_state", "UNKNOWN")
                state_zh = _TRANSPORT_STATE_ZH.get(raw_state, raw_state)
                title = track.get("title") or "未知曲目"
                artist = track.get("artist") or ""
                vol = int(sp.volume)
                timer_sec = coord.get_sleep_timer()
                track_desc = f"{artist}的{title}" if artist else title
                reply = f"{label}{state_zh}，当前曲目是{track_desc}，音量百分之{vol}。"
                if timer_sec:
                    reply += f"睡眠定时还剩约{max(1, round(timer_sec / 60))}分钟。"
                return ToolResult(
                    ok=True,
                    reply_text=reply,
                    data={"state": raw_state, "title": title, "artist": artist, "volume": vol},
                )
            if action == "list_favorites":
                pls, favs = self._refresh_catalog_sync(sp, force=True)
                am_cnt = sum(1 for e in favs if e.source == "apple_music")
                ne_cnt = sum(1 for e in favs if e.source == "netease")
                sample_pls = "、".join(e.title for e in pls[:3])
                return ToolResult(
                    ok=True,
                    reply_text=(
                        f"目前有{len(pls)}个 Sonos 播放列表，比如{sample_pls}；"
                        f"云端收藏夹共{len(favs)}个，其中 Apple Music {am_cnt}个，网易云音乐 {ne_cnt}个。"
                    ),
                    data={"playlists": len(pls), "favorites": len(favs)},
                )
            if action in ("play_music", "play_favorite"):
                if not query:
                    return ToolResult(ok=False, reply_text="请告诉我你想播放哪一个歌单、歌手或歌曲。")

                # Explicit local NAS request
                if source == "local_nas":
                    played = self._search_and_play_local_nas(coord, query)
                    if not played:
                        return ToolResult(ok=False, reply_text=f"在本地 NAS 曲库里没有找到和{query}匹配的音乐。")
                    return ToolResult(
                        ok=True,
                        reply_text=f"好的，正在用{label}播放{played}。",
                        data={"source": "local_nas", "played": played},
                    )

                # Search Sonos Playlists & Cloud Favorites in priority order
                entry = self._match_catalog_entry(query, source, sp)
                if entry is not None:
                    src_label = _SOURCE_LABEL_ZH.get(entry.source, entry.source)
                    if entry.source == "sonos_playlist":
                        self._play_sonos_playlist_on_coordinator(coord, entry.item)
                    else:
                        self._play_favorite_on_coordinator(coord, entry.item)
                    return ToolResult(
                        ok=True,
                        reply_text=f"好的，正在用{label}播放{src_label}《{entry.title}》。",
                        data={"source": entry.source, "title": entry.title},
                    )

                # If source == auto, fall back to Local NAS Music Library as final tier
                if source == "auto":
                    played = self._search_and_play_local_nas(coord, query)
                    if played:
                        return ToolResult(
                            ok=True,
                            reply_text=f"好的，正在用{label}播放{played}。",
                            data={"source": "local_nas", "played": played},
                        )

                src_desc = _SOURCE_LABEL_ZH.get(source, "已接入的音源")
                return ToolResult(ok=False, reply_text=f"在{src_desc}里没有找到和{query}匹配的音乐。")

            if action == "set_sleep_timer":
                if minutes is None:
                    return ToolResult(ok=False, reply_text="请告诉我多少分钟后停止播放。")
                mins = int(minutes)
                if mins <= 0:
                    coord.set_sleep_timer(None)
                    return ToolResult(ok=True, reply_text=f"已取消{label}的睡眠定时。")
                coord.set_sleep_timer(mins * 60)
                return ToolResult(ok=True, reply_text=f"已设置{label}{mins}分钟后自动停止播放。")
            if action == "group_all":
                coord.partymode()
                return ToolResult(ok=True, reply_text=f"已开启全屋同步，所有音箱正跟随{label}播放。")
            if action == "group_join":
                if not target_room:
                    coord.partymode()
                    return ToolResult(ok=True, reply_text=f"已将全屋音箱同步到{label}。")
                target_sp = self._resolve_speaker_sync(target_room, source_room)
                if target_sp is None:
                    return ToolResult(ok=False, reply_text=f"没有找到{target_room}的音箱。")
                target_coord = target_sp.group.coordinator if target_sp.group else target_sp
                sp.join(target_coord)
                target_label = self._friendly_name(target_sp.player_name)
                return ToolResult(ok=True, reply_text=f"已将{label}加入到{target_label}一起播放。")
            if action == "ungroup":
                sp.unjoin()
                return ToolResult(ok=True, reply_text=f"已取消{label}的多房间联动。")
            if action == "set_play_mode":
                if play_mode not in _PLAY_MODE_ZH:
                    return ToolResult(ok=False, reply_text="暂不支持这个播放模式。")
                coord.play_mode = play_mode
                return ToolResult(ok=True, reply_text=f"已将{label}切换为{_PLAY_MODE_ZH[play_mode]}。")

            return ToolResult(ok=False, reply_text="暂不支持这个音箱操作。")

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:
            logger.exception("Sonos action '%s' failed", action)
            return ToolResult(ok=False, reply_text="控制 Sonos 音箱时出错了，请稍后再试。")
