import logging
import aiohttp
from homeassistant.const import Platform
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, LOGGER_NAME, CONF_CLIENT_ID, CONF_IGNORE_SSL
from .conn.websocket import start_websocket_connection, stop_websocket_connection
from .device_manager import initialize_devices_and_groups
from .conn.token_manager import TokenManager

_LOGGER = logging.getLogger(f"{LOGGER_NAME}_{__name__}")

PLATFORMS = [Platform.SENSOR, Platform.CAMERA, Platform.TEXT, Platform.BUTTON]

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """设置配置项"""
    hass.data.setdefault(DOMAIN, {})

    # 清理已移除的"远程开锁数据"实体
    registry = er.async_get(hass)
    stale_entities = [
        entity.entity_id for entity in registry.entities.values()
        if entity.platform == DOMAIN and (entity.unique_id or "").endswith("_unlock_data_input")
    ]
    for entity_id in stale_entities:
        registry.async_remove(entity_id)
        _LOGGER.info(f"已移除旧的开锁数据实体: {entity_id}")

    client_id = entry.data.get(CONF_CLIENT_ID)
    ignore_ssl = entry.data.get(CONF_IGNORE_SSL, False)
    token_manager = TokenManager(hass, entry)
    
    # 创建 session 配置
    timeout = aiohttp.ClientTimeout(total=30, connect=10)
    connector = aiohttp.TCPConnector(
        ssl=not ignore_ssl,
        enable_cleanup_closed=True
    )
    session = aiohttp.ClientSession(
        connector=connector,
        timeout=timeout,
        raise_for_status=False
    )

    try:
        # 获取初始 token
        access_token = await token_manager.get_token(session)
        if not access_token:
            if session and not session.closed:
                await session.close()
            return False
            
        # 存储 session 和其他数据
        hass.data[DOMAIN].update({
            "client_id": token_manager.client_id or client_id,
            "session": session,
        })

        # 初始化设备和组信息
        try:
            entities_to_add = []
            entities_by_device = {}

            def add_entities_callback(new_entities):
                """按设备ID组织实体"""
                nonlocal entities_by_device
                for entity in new_entities:
                    if hasattr(entity, '_device'):
                        device_id = entity._device.device_id
                        if device_id not in entities_by_device:
                            entities_by_device[device_id] = []
                        entities_by_device[device_id].append(entity)
                entities_to_add.extend(new_entities)

            await initialize_devices_and_groups(hass, entry, session, add_entities_callback)
            if not entities_to_add:
                return False

            # 存储创建的实体，按设备ID组织
            hass.data[DOMAIN].update({
                "session": session,
                "devices": entities_by_device,
                entry.entry_id: {
                    "entities": entities_to_add
                }
            })

            # 注册平台
            await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

            # 启动 WebSocket 连接(保存任务, 卸载时取消)
            hass.data[DOMAIN]["ws_task"] = hass.loop.create_task(
                start_websocket_connection(hass, entry, session)
            )

            _LOGGER.info(f"KiwiOT 集成已成功初始化，添加了 {len(entities_to_add)} 个实体")
            return True

        except Exception as e:
            _LOGGER.error(f"设置集成时发生错误: {e}")
            if session:
                await session.close()
            return False

    except Exception as e:
        _LOGGER.error(f"获取 token 时发生错误: {e}")
        return False

    finally:
        if connector:
            connector._cleanup = True

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    # 首先卸载所有平台
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    
    if unload_ok:
        # 停止 WebSocket 连接任务
        ws_task = hass.data[DOMAIN].get("ws_task")
        if ws_task:
            await stop_websocket_connection(ws_task)
            hass.data[DOMAIN].pop("ws_task", None)

        # 关闭 session
        session = hass.data[DOMAIN].get("session")
        if session:
            await session.close()
        
        # 清理该条目的数据
        if entry.entry_id in hass.data[DOMAIN]:
            hass.data[DOMAIN].pop(entry.entry_id)
        
        # 如果没有其他条目使用这个域，则完全删除域数据
        if not hass.data[DOMAIN]:
            hass.data.pop(DOMAIN)
            
        _LOGGER.info("KiwiOT 集成已成功卸载")
    
    return unload_ok