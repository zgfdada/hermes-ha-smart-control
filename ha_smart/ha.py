"""Small synchronous Home Assistant transport. No credentials or live state on disk."""

import json
import math
import logging
import re
import urllib.request
from urllib.parse import urlsplit


_ENTITY = re.compile(r"(?:light|climate)\.[a-z0-9_]+")


class HomeAssistantError(RuntimeError):
    """Sanitized transport/registry failure suitable for reporting to callers."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _number(value):
    return type(value) in (float, int) and math.isfinite(value)


def _targets(ids, domain=None):
    if not isinstance(ids, (list, tuple)) or not ids:
        raise ValueError("需要具体的实体列表")
    for item in ids:
        if not isinstance(item, str) or not _ENTITY.fullmatch(item):
            raise ValueError("实体标识无效")
        if domain is not None and item.split(".", 1)[0] != domain:
            raise ValueError("实体与服务类型不符")
    return list(dict.fromkeys(ids))


def _index(rows, key):
    """An incomplete or ambiguous result must not replace a working directory."""
    if not isinstance(rows, list):
        raise HomeAssistantError("HA 返回的清单格式有误")
    result = {}
    for row in rows:
        ident = row.get(key) if isinstance(row, dict) else None
        if not isinstance(ident, str) or not ident or ident in result:
            raise HomeAssistantError("HA 清单包含缺失或重复的标识")
        result[ident] = row
    return result


def _aliases(row):
    values = row.get("aliases") or []
    if not isinstance(values, list):
        raise HomeAssistantError("HA 别名格式有误")
    # A null entry stands for HA's computed name, already available in friendly_name.
    return sorted({a.strip() for a in values if isinstance(a, str) and a.strip()})


def _metadata(areas, devices, entities, states):
    """Explicit field selection keeps temperatures, availability and history out of SQLite."""
    areas = _index(areas, "area_id")
    devices = _index(devices, "id")
    states = _index(states, "entity_id")
    rows = []
    for eid, row in entities.items():
        if not _ENTITY.fullmatch(eid) or eid not in states:
            continue
        if row.get("hidden_by") or row.get("disabled_by"):
            continue
        device_id = row.get("device_id")
        device = devices.get(device_id, {})
        if (device_id and not device) or device.get("disabled_by") or device.get("hidden_by"):
            continue
        area_id = row.get("area_id") or device.get("area_id")
        if area_id and area_id not in areas:
            continue
        attributes = states[eid]["attributes"]
        # Do not silently drop unknown members: the planner must validate the entire group.
        members = attributes.get("entity_id", [])
        if not isinstance(members, list) or not all(isinstance(m, str) for m in members):
            raise HomeAssistantError("HA 设备组成员格式无效")
        rows.append({
            "entity_id": eid,
            "name": attributes.get("friendly_name") or eid,
            "area": areas.get(area_id, {}).get("name") or "",
            "device": device.get("name_by_user") or device.get("name") or "",
            "aliases": _aliases(row),
            "members": list(members),
            "min_temp": attributes.get("min_temp") if _number(attributes.get("min_temp")) else None,
            "max_temp": attributes.get("max_temp") if _number(attributes.get("max_temp")) else None,
        })
    return sorted(rows, key=lambda row: row["entity_id"])


class HomeAssistant:
    """Base URL points to the HA application root, including any reverse proxy prefix."""

    def __init__(self, url: str, token: str, timeout: float = 10):
        try:
            parts = urlsplit(url)
            valid = (
                parts.scheme in ("http", "https") and parts.hostname and parts.port != 0
                and parts.username is None and not parts.query and not parts.fragment
                and "\\" not in url and not any(c.isspace() or ord(c) < 32 for c in url)
            )
        except (ValueError, TypeError, AttributeError):
            valid = False
        if not valid:
            raise ValueError("请填写 HA 根地址，勿包含认证信息、查询参数或片段")
        if not isinstance(token, str) or not token.isascii() or not token.isprintable() or not token or " " in token:
            raise ValueError("HA 令牌缺失或格式无效")
        if not _number(timeout) or timeout <= 0:
            raise ValueError("HA 超时必须是正数")
        self._url = url.rstrip("/") + "/api/"
        self._ws_url = ("wss" if parts.scheme == "https" else "ws") + self._url[len(parts.scheme):] + "websocket"
        self._token = token
        self._timeout = timeout
        self._http = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def _request(self, path, body=None):
        try:
            request = urllib.request.Request(
                self._url + path,
                data=json.dumps(body, allow_nan=False).encode() if body is not None else None,
                headers={"Authorization": "Bearer " + self._token, "Content-Type": "application/json"},
            )
            with self._http.open(request, timeout=self._timeout) as response:
                return json.load(response)
        except Exception:
            # No retry. Even an expired timeout might follow a successful physical action.
            if body is not None:
                raise HomeAssistantError("HA 操作结果未知，请先核对设备状态") from None
            raise HomeAssistantError("无法读取 HA 状态，请检查连接和权限") from None

    def catalog(self) -> list[dict]:
        """Read registries and one live snapshot over a single authenticated socket."""
        try:
            from websockets.sync.client import connect
            from websockets.uri import parse_uri
        except ImportError:
            raise HomeAssistantError("同步目录需要安装 websockets>=15,<17") from None
        try:
            # Keep raw authentication frames out of the host application's debug logs.
            ws = connect(
                self._ws_url, open_timeout=self._timeout, close_timeout=self._timeout,
                proxy=None, max_size=32 * 1024 * 1024, logger=logging.Logger(
                    "ha_smart.transport", level=logging.CRITICAL
                ),
            )
            try:
                # The sync client rejects HTTP redirects. Recheck the resolved endpoint
                # as well, before sending credentials, to guard against future changes.
                if ws.protocol.uri != parse_uri(self._ws_url):
                    raise HomeAssistantError("HA WebSocket 地址已改变，已停止认证")
                if json.loads(ws.recv(timeout=self._timeout)).get("type") != "auth_required":
                    raise HomeAssistantError("HA 未返回预期的认证请求")
                ws.send(json.dumps({"type": "auth", "access_token": self._token}))
                if json.loads(ws.recv(timeout=self._timeout)).get("type") != "auth_ok":
                    raise HomeAssistantError("HA 认证未通过")
                sequence = 0

                def query(command, **kwargs):
                    nonlocal sequence
                    sequence += 1
                    ws.send(json.dumps({"id": sequence, "type": command, **kwargs}))
                    reply = json.loads(ws.recv(timeout=self._timeout))
                    if reply.get("type") != "result" or reply.get("id") != sequence:
                        raise HomeAssistantError("HA 目录响应的请求标识不符")
                    if reply.get("success") is not True:
                        code = reply.get("error", {}).get("code")
                        if (command == "config/entity_registry/get_entries"
                                and code in ("unknown_command", "invalid_format")):
                            # Older HA only supports fetching one registry entry at a time.
                            return {
                                eid: query("config/entity_registry/get", entity_id=eid)
                                for eid in kwargs["entity_ids"]
                            }
                        raise HomeAssistantError("HA 目录请求失败，请检查注册表读取权限")
                    return reply["result"]

                areas = query("config/area_registry/list")
                devices = query("config/device_registry/list")
                entities = _index(query("config/entity_registry/list"), "entity_id")
                rows = _metadata(areas, devices, entities, query("get_states"))
                # Modern HA's partial list omits aliases. Fetch only visible targets.
                pending = {r["entity_id"]: r for r in rows if "aliases" not in entities[r["entity_id"]]}
                if pending:
                    detail = query("config/entity_registry/get_entries", entity_ids=list(pending))
                    for eid, row in pending.items():
                        item = detail[eid]
                        if (not item or item.get("entity_id") != eid or item.get("disabled_by")
                                or item.get("hidden_by")):
                            raise HomeAssistantError("同步期间 HA 实体已变更，请重新同步")
                        row["aliases"] = _aliases(item)
                return rows
            finally:
                ws.close()
        except HomeAssistantError:
            raise
        except Exception:
            raise HomeAssistantError("无法同步 HA 目录，请检查 WebSocket 连接和注册表格式") from None

    def states(self, ids: list[str]) -> dict[str, dict]:
        """Read one consistent snapshot; return only explicitly requested entities."""
        ids = _targets(ids)
        rows = _index(self._request("states"), "entity_id")
        result = {}
        for eid in ids:
            row = rows.get(eid, {})
            if not isinstance(row.get("state"), str) or not isinstance(row.get("attributes"), dict):
                raise HomeAssistantError("HA 未返回目标实体的完整状态")
            result[eid] = {"state": row["state"], "attributes": row["attributes"]}
        return result

    def service(self, domain: str, service: str, ids: list[str], data: dict) -> None:
        """One POST per explicitly allowed action. The caller must verify with states()."""
        targets = _targets(ids, domain)
        if not isinstance(data, dict):
            raise ValueError("服务参数格式有误")
        if domain == "light" and service in ("turn_on", "turn_off") and not data:
            payload = {}
        elif (domain == "climate" and service == "set_temperature"
              and set(data) == {"temperature"} and _number(data["temperature"])):
            payload = {"temperature": data["temperature"]}
        else:
            raise ValueError("服务或参数不在允许范围内")
        changed = self._request("services/" + domain + "/" + service, {"entity_id": targets, **payload})
        if not isinstance(changed, list):
            raise HomeAssistantError("HA 服务响应格式有误，请先核对设备状态")
