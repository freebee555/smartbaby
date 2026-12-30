from __future__ import annotations

import logging
from typing import Any

import httpx

from tools.base import BaseTool, RiskLevel, ToolResult

logger = logging.getLogger(__name__)

HARD_BLOCKED_DOMAINS = frozenset(
    {"lock", "alarm_control_panel", "hassio", "shell_command", "script", "automation"}
)

_HVAC_MODE_ZH: dict[str, str] = {
    "auto": "自动",
    "cool": "制冷",
    "dry": "除湿",
    "heat": "制热",
    "fan_only": "送风",
    "off": "关闭",
}

_STATE_ZH: dict[str, str] = {
    "on": "开启",
    "off": "关闭",
    "unavailable": "离线不可用",
    "unknown": "未知",
    **_HVAC_MODE_ZH,
}


class HomeAssistantTool(BaseTool):
    """Adapter 2: Home Assistant REST API with strict double-layer allowlist.

    Layer 1: Only device aliases enumerated in devices.yaml are accepted (never arbitrary entity_id).
    Layer 2: Service must be in both the device's allowed_services (or read-only get_state)
             and outside HARD_BLOCKED_DOMAINS.
    """

    name = "home_assistant_control"
    description = (
        "查询或控制已登记在安全白名单中的智能家居设备（如床头灯、浴霸灯、网关夜灯、浴霸换气/吹风/暖风/模式、空调）。"
        "支持开关、查询设备当前状态（get_state）、调节灯光亮度/色温/效果、以及调节空调模式/温度/风速。"
    )

    def __init__(self, ha_config: dict[str, Any], devices_config: dict[str, Any]) -> None:
        self.ha_config = ha_config
        self.enabled = bool(ha_config.get("enabled", False))
        self.base_url = str(ha_config.get("base_url", "")).rstrip("/")
        self.access_token = str(ha_config.get("access_token", ""))
        self.timeout_sec = float(ha_config.get("timeout_sec", 4.0))
        self.devices: dict[str, dict[str, Any]] = devices_config.get("devices", {})
        self.blocked_domains = HARD_BLOCKED_DOMAINS | set(ha_config.get("blocked_domains", []))
        self._alias_index: dict[str, str] = {}
        for canonical_name, spec in self.devices.items():
            self._alias_index[canonical_name] = canonical_name
            for alias in spec.get("aliases", []):
                self._alias_index[alias] = canonical_name

    def resolve_device(self, device_alias: str) -> tuple[str, dict[str, Any]] | None:
        canonical = self._alias_index.get(device_alias.strip())
        if not canonical:
            return None
        return canonical, self.devices[canonical]

    def list_whitelisted_devices(self) -> list[dict[str, Any]]:
        items = []
        for name, spec in self.devices.items():
            items.append(
                {
                    "name": name,
                    "aliases": spec.get("aliases", []),
                    "room": spec.get("room", ""),
                    "entity_id": spec.get("entity_id", ""),
                    "domain": spec.get("domain", ""),
                    "allowed_services": spec.get("allowed_services", []),
                    "risk": spec.get("risk", "LOW"),
                }
            )
        return items

    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "device_name": {
                    "type": "string",
                    "enum": sorted(self._alias_index.keys()),
                    "description": "仅限白名单中的设备中文名称或别名",
                },
                "service": {
                    "type": "string",
                    "enum": [
                        "get_state",
                        "turn_on",
                        "turn_off",
                        "set_hvac_mode",
                        "set_temperature",
                        "set_fan_mode",
                        "set_preset_mode",
                    ],
                    "description": "执行动作：get_state 查询状态，turn_on/turn_off 开关，set_* 调节空调或浴霸模式",
                },
                "params": {
                    "type": "object",
                    "description": (
                        "可选参数：灯光支持 brightness_pct(1-100)、color_temp_kelvin(1700-6500)、effect(日光/月光)；"
                        "空调支持 hvac_mode(auto/cool/dry/heat/fan_only/off)、temperature(16-30)、fan_mode(自动/低/中/高)；"
                        "浴霸模式支持 preset_mode(待机/干燥/除雾)。"
                    ),
                },
            },
            "required": ["device_name", "service"],
        }

    def assess_risk(self, arguments: dict[str, Any], source_room: str) -> RiskLevel:
        resolved = self.resolve_device(str(arguments.get("device_name", "")))
        if not resolved:
            return RiskLevel.BLOCKED
        _, spec = resolved
        domain = str(spec.get("domain", ""))
        service = str(arguments.get("service", ""))
        if domain in self.blocked_domains:
            return RiskLevel.BLOCKED
        # Read-only state queries on whitelisted devices are always LOW risk
        if service == "get_state":
            return RiskLevel.LOW
        if service not in set(spec.get("allowed_services", [])):
            return RiskLevel.BLOCKED
        base_risk = RiskLevel(spec.get("risk", "LOW"))
        # Turning OFF a CONFIRM device (e.g. heater) is always safe and allowed immediately
        if base_risk == RiskLevel.CONFIRM and service == "turn_off":
            return RiskLevel.LOW
        return base_risk

    @staticmethod
    def _sanitize_params(domain: str, service: str, raw_params: Any) -> dict[str, Any]:
        if not isinstance(raw_params, dict):
            return {}
        clean: dict[str, Any] = {}
        if domain == "light" and service == "turn_on":
            if "brightness_pct" in raw_params and raw_params["brightness_pct"] is not None:
                clean["brightness_pct"] = max(1, min(100, int(raw_params["brightness_pct"])))
            if "color_temp_kelvin" in raw_params and raw_params["color_temp_kelvin"] is not None:
                clean["color_temp_kelvin"] = max(1700, min(6500, int(raw_params["color_temp_kelvin"])))
            if "effect" in raw_params and raw_params["effect"]:
                clean["effect"] = str(raw_params["effect"])
        elif domain == "climate":
            if service == "set_hvac_mode" and raw_params.get("hvac_mode") in _HVAC_MODE_ZH:
                clean["hvac_mode"] = str(raw_params["hvac_mode"])
            elif service == "set_temperature" and raw_params.get("temperature") is not None:
                clean["temperature"] = max(16, min(30, int(round(float(raw_params["temperature"])))))
                if raw_params.get("hvac_mode") in _HVAC_MODE_ZH:
                    clean["hvac_mode"] = str(raw_params["hvac_mode"])
            elif service == "set_fan_mode" and raw_params.get("fan_mode") in {"自动", "低", "中", "高"}:
                clean["fan_mode"] = str(raw_params["fan_mode"])
            elif service == "set_preset_mode" and raw_params.get("preset_mode") in {"待机", "干燥", "除雾"}:
                clean["preset_mode"] = str(raw_params["preset_mode"])
        return clean

    async def _query_state(self, canonical_name: str, entity_id: str) -> ToolResult:
        headers = {"Authorization": f"Bearer {self.access_token}"}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
                resp = await client.get(f"{self.base_url}/api/states/{entity_id}", headers=headers)
                resp.raise_for_status()
                data = resp.json()
        except Exception:
            logger.exception("HA state query failed for %s", entity_id)
            return ToolResult(ok=False, reply_text=f"查询{canonical_name}状态失败，请检查家居网关。")

        raw_state = str(data.get("state", "unknown"))
        attrs = data.get("attributes") or {}
        state_zh = _STATE_ZH.get(raw_state, raw_state)
        parts = [f"{canonical_name}当前是{state_zh}状态"]
        if attrs.get("brightness") is not None and raw_state == "on":
            pct = max(1, round(int(attrs["brightness"]) * 100 / 255))
            parts.append(f"亮度约百分之{pct}")
        if attrs.get("temperature") is not None and entity_id.startswith("climate.") and raw_state != "off":
            parts.append(f"设定温度{attrs['temperature']}度")
        if attrs.get("preset_mode") and entity_id.startswith("climate.") and attrs["preset_mode"] != "待机":
            parts.append(f"模式为{attrs['preset_mode']}")
        return ToolResult(ok=True, reply_text="，".join(parts) + "。", data={"state": raw_state, "attributes": attrs})

    async def execute(self, arguments: dict[str, Any], source_room: str) -> ToolResult:
        risk = self.assess_risk(arguments, source_room)
        if risk == RiskLevel.BLOCKED:
            return ToolResult(ok=False, reply_text="该设备或操作不在允许白名单内，已拒绝执行。")
        if not self.enabled:
            return ToolResult(ok=False, reply_text="Home Assistant 适配器尚未启用。")

        resolved = self.resolve_device(str(arguments["device_name"]))
        assert resolved is not None
        canonical_name, spec = resolved
        domain = str(spec["domain"])
        service = str(arguments["service"])
        entity_id = str(spec["entity_id"])

        if service == "get_state":
            return await self._query_state(canonical_name, entity_id)

        sanitized = self._sanitize_params(domain, service, arguments.get("params"))
        payload: dict[str, Any] = {"entity_id": entity_id, **sanitized}

        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
                resp = await client.post(
                    f"{self.base_url}/api/services/{domain}/{service}",
                    headers=headers,
                    json=payload,
                )
                resp.raise_for_status()
        except Exception:
            logger.exception("HA REST call failed for %s (%s.%s)", entity_id, domain, service)
            return ToolResult(ok=False, reply_text=f"控制{canonical_name}失败，请检查家居网关。")

        if service == "turn_on":
            extras = []
            if "brightness_pct" in sanitized:
                extras.append(f"亮度调到百分之{sanitized['brightness_pct']}")
            if "color_temp_kelvin" in sanitized:
                extras.append(f"色温{sanitized['color_temp_kelvin']}开尔文")
            if "effect" in sanitized:
                extras.append(f"切换为{sanitized['effect']}模式")
            suffix = f"，{'，'.join(extras)}" if extras else ""
            return ToolResult(ok=True, reply_text=f"已为你打开{canonical_name}{suffix}。")
        if service == "turn_off":
            return ToolResult(ok=True, reply_text=f"已为你关闭{canonical_name}。")
        if service == "set_hvac_mode" and "hvac_mode" in sanitized:
            return ToolResult(
                ok=True,
                reply_text=f"已将{canonical_name}切换为{_HVAC_MODE_ZH[sanitized['hvac_mode']]}模式。",
            )
        if service == "set_temperature" and "temperature" in sanitized:
            return ToolResult(
                ok=True,
                reply_text=f"已将{canonical_name}温度设为{sanitized['temperature']}度。",
            )
        if service == "set_fan_mode" and "fan_mode" in sanitized:
            return ToolResult(
                ok=True,
                reply_text=f"已将{canonical_name}风速调为{sanitized['fan_mode']}。",
            )
        if service == "set_preset_mode" and "preset_mode" in sanitized:
            return ToolResult(
                ok=True,
                reply_text=f"已将{canonical_name}切换为{sanitized['preset_mode']}模式。",
            )
        return ToolResult(ok=True, reply_text=f"已为你控制{canonical_name}。")
