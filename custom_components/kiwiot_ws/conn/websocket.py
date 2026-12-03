import logging
import aiohttp
import asyncio
import re
import random
import json
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Optional, Dict, Any
from ..entity.lock import KiwiLockEvent, KiwiLockCamera, KiwiLockStatus
from ..const import LOGGER_NAME, WS_URL, DOMAIN
from .utils import convert_wsevent_format, convert_media_event_format
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.components import persistent_notification
from .userinfo import get_llock_userinfo
from .token_manager import TokenManager

_LOGGER = logging.getLogger(f"{LOGGER_NAME}_{__name__}")

DOORBELL_EVENTS = {"DOOR_BELL_RING"}

response_futures: Dict[str, asyncio.Future] = {}

async def generate_uuid() -> str:
    """生成符合特定格式的 UUID 字符串。"""
    def replace_x_or_y(match):
        char = match.group(0)
        return hex(random.randint(8, 11))[2] if char == 'y' else hex(random.randint(0, 15))[2]

    uuid_pattern = 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'
    return re.sub(r'[xy]', replace_x_or_y, uuid_pattern)

async def start_websocket_connection(hass, entry, session):
    """启动 WebSocket 连接并维护心跳和消息处理."""
    token_manager = TokenManager(hass, entry)
    base_retry_delay = 5

    msg_queue = asyncio.Queue()
    hass.data[DOMAIN]["msg_queue"] = msg_queue

    retry_count = 0
    while True:
        try:
            if session.closed:
                _LOGGER.warning("Session已关闭,停止WebSocket连接") 
                return
            if DOMAIN not in hass.data:
                _LOGGER.warning("集成已被移除,停止WebSocket连接")
                return

            access_token = await token_manager.get_token(session)
            if not access_token:
                raise ValueError("未能获取有效的 access_token")

            ws_url = f"{WS_URL}/?access_token={access_token}"

            async with session.ws_connect(ws_url) as ws:
                hass.data[DOMAIN]["ws"] = ws
                _LOGGER.info(f"WebSocket 连接已建立 (重试次数: {retry_count})")
                # 连接成功后重置重试计数, 避免退避时间不断增长
                retry_count = 0

                tasks = [
                    asyncio.create_task(send_heartbeat(ws)),
                    asyncio.create_task(handle_websocket_messages(ws, hass, entry)),
                    asyncio.create_task(process_message_queue(ws, msg_queue))
                ]

                try:
                    # 任一任务结束(即使没有抛异常, 例如服务端主动断开连接)都要退出并重连
                    done, _ = await asyncio.wait(
                        tasks,
                        return_when=asyncio.FIRST_COMPLETED
                    )
                except asyncio.CancelledError:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    _LOGGER.info("WebSocket任务被取消")
                    return
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()

                await asyncio.gather(*tasks, return_exceptions=True)

                for task in done:
                    if task.cancelled():
                        continue
                    exc = task.exception()
                    if exc:
                        _LOGGER.error(f"WebSocket任务异常: {exc}")
                        raise exc

                _LOGGER.warning(f"WebSocket 连接已断开 (close_code: {ws.close_code}), 准备重连")

        except aiohttp.ClientError as e:
            if "Session is closed" in str(e):
                _LOGGER.warning("Session已关闭,停止重试")
                return
            _LOGGER.error(f"WebSocket 连接错误: {e}")
            retry_count += 1

        except Exception as e:
            _LOGGER.error(f"WebSocket 连接发生未知异常: {e}")
            retry_count += 1

        # 无限重连，除非集成被移除或 session 关闭
        if DOMAIN not in hass.data or session.closed:
            _LOGGER.warning("集成已被移除或session已关闭,停止重连")
            return
        wait_time = base_retry_delay * min(10, 2 ** retry_count)
        _LOGGER.info(f"等待 {wait_time} 秒后重试连接 (当前重试次数: {retry_count})")
        await asyncio.sleep(wait_time)

async def send_heartbeat(ws):
    """发送心跳消息。"""

    interval = 30
    try:
        while not ws.closed:
            uuid = await generate_uuid()
            ping_message = {
                "header": {
                    "namespace": "Iot.Application",
                    "name": "Ping",
                    "messageId": uuid,
                    "payloadVersion": 1
                }
            }
            await ws.send_json(ping_message)
            _LOGGER.debug("心跳消息已发送")
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        _LOGGER.info("心跳任务被取消")
        raise
    except Exception as e:
        _LOGGER.error(f"心跳消息发送失败: {e}")
        raise

async def send_unlock_command(hass, send_token, unlock_data, device_id) -> bool:
    """发送开锁指令并等待设备响应"""
    try:
        msg_queue = hass.data.get(DOMAIN, {}).get("msg_queue")
        if not msg_queue:
            _LOGGER.error("消息队列未初始化")
            return False

        uuid = await generate_uuid()
        msg = {
            "header": {
                "namespace": "Iot.Device",
                "name": "Ctrl", 
                "messageId": uuid,
                "payloadVersion": 1,
                "secureToken": send_token
            },
            "payload": {
                "did": device_id,
                "verify": True,
                "data": unlock_data
            }
        }

        await msg_queue.put(msg)
        _LOGGER.info(f"开锁指令已发送: {device_id}")
        return True

    except asyncio.CancelledError:
        raise
    except Exception as e:
        _LOGGER.error(f"发送开锁指令失败: {e}")
        return False

async def handle_websocket_messages(ws, hass, entry):
    """处理 WebSocket 消息并更新实体状态"""
    try:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                    _LOGGER.info(f"接收到消息: {data}")
                    
                    header = data.get("header", {})
                    if header.get("name") == "CtrlResponse":
                        message_id = header.get("messageId")
                        if message_id in response_futures:
                            response_futures[message_id].set_result(data)
                            del response_futures[message_id]
                            continue
                    
                    if header.get("name") == "ErrorResponse":
                        code = data.get("payload", {}).get("errorCode")
                        if code == "DEVICE_ERROR_PARAMS":
                            _LOGGER.warning(
                                "开锁被拒绝(DEVICE_ERROR_PARAMS): 门铃未呼入或访客会话不存在, "
                                "需要有人按门铃后在呼入期间开锁"
                            )
                        else:
                            _LOGGER.warning(f"设备指令失败: {code}")
                        continue

                    if (header.get("namespace") == "Iot.Device" and 
                        header.get("name") == "EventNotify"):
                        await process_device_event(hass, entry, data)
                        
                except json.JSONDecodeError as e:
                    _LOGGER.error(f"JSON解析错误: {e}")
                    continue
                    
            elif msg.type == aiohttp.WSMsgType.ERROR:
                _LOGGER.error(f"WebSocket 错误: {msg.data}")
                break
            elif msg.type == aiohttp.WSMsgType.CLOSED:
                _LOGGER.warning("WebSocket 连接已关闭")
                break
            
    except asyncio.CancelledError:
        _LOGGER.info("WebSocket消息处理任务被取消")
        raise
    except Exception as e:
        _LOGGER.error(f"处理 WebSocket 消息时发生错误: {e}")
        for future in response_futures.values():
            if not future.done():
                future.set_exception(e)
        raise
    finally:
        for future in response_futures.values():
            if not future.done():
                future.cancel()

async def process_device_event(hass, entry, data):
    """处理设备事件通知"""
    payload = data.get("payload", {})
    device_id = payload.get("did")
    event_name = payload.get("name")
    event_type = payload.get("level")
    
    try:
        if event_name in {"UNLOCKED", "LOCKED"}:
            payload = await convert_wsevent_format(payload)
        elif event_name in DOORBELL_EVENTS:
            payload = await convert_media_event_format(payload) or payload
        elif event_type == "CRITICAL" and event_name == "REMOTE_UNLOCK":
            payload = await convert_media_event_format(payload)
        else:
            _LOGGER.warning(f"未知事件类型: {payload}")
            
        _LOGGER.debug(f"事件数据格式化: {payload}")
        await update_device_state(hass, entry, device_id, payload)

        if event_name in DOORBELL_EVENTS:
            await notify_doorbell(hass, device_id, payload)
        
    except Exception as e:
        _LOGGER.error(f"处理设备事件失败: {e}")

async def notify_doorbell(hass, device_id, event_data):
    """门铃事件: 触发HA总线事件并创建持久通知"""
    try:
        domain_data = hass.data.get(DOMAIN, {})
        entities = domain_data.get("devices", {}).get(device_id, [])
        device_name = device_id
        for entity in entities:
            device = getattr(entity, "_device", None)
            if device is not None:
                device_name = getattr(device, "name", device_id)
                break

        data = (event_data or {}).get("data") or {}
        image = data.get("image", {}).get("uri") or data.get("image_uri")
        event_payload = {
            "device_id": device_id,
            "device_name": device_name,
            "event_name": (event_data or {}).get("name") or "DOOR_BELL_RING",
            "level": (event_data or {}).get("level"),
            "created_at": (event_data or {}).get("created_at"),
            "image_uri": image,
            "media": data.get("media"),
        }
        hass.bus.async_fire(f"{DOMAIN}_doorbell", event_payload)

        time_text = event_payload["created_at"] or datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()
        message = f"**{device_name} 门铃响了**\n\n时间: {time_text}"
        if image:
            message += f"\n\n[查看门铃抓拍]({image})"
        await persistent_notification.async_create(
            hass,
            message,
            title="KiwiOT 门铃",
            notification_id=f"{DOMAIN}_doorbell_{device_id}",
        )
    except Exception as e:
        _LOGGER.error(f"发送门铃通知失败: {e}")

async def update_device_state(hass, entry, device_id, event_data):
    """根据WebSocket消息更新设备实体状态"""
    try:
        domain_data = hass.data.get(DOMAIN, {})
        device_entities = domain_data.get("devices", {}).get(device_id, [])
        
        if not device_entities:
            _LOGGER.warning(f"未找到设备ID {device_id} 对应的实体")
            return
            
        session = domain_data.get("session")
        if not session:
            _LOGGER.error("无法获取会话实例")
            return
            
        users = await get_llock_userinfo(hass, entry, device_id, session)
        
        update_tasks = []
        for entity in device_entities:
            if isinstance(entity, KiwiLockEvent):
                update_tasks.append(update_lock_event(entity, event_data, users))
            elif isinstance(entity, KiwiLockStatus) and event_data.get("name") in {"UNLOCKED", "LOCKED", "LOCK_INDOOR_BUTTON_UNLOCK"}:
                update_tasks.append(update_lock_status(entity, event_data))
            elif isinstance(entity, KiwiLockCamera) and event_data.get("data"):
                update_tasks.append(update_camera(entity, event_data))
                
        await asyncio.gather(*update_tasks, return_exceptions=True)
        async_dispatcher_send(hass, f"{DOMAIN}_{device_id}_update")
            
    except Exception as e:
        _LOGGER.error(f"更新设备状态失败: {e}，错误数据结构：{event_data}")

async def update_lock_event(entity, event_data, users):
    """更新门锁事件实体"""
    try:
        entity._event = event_data
        entity._users = users
        if "created_at" in event_data:
            timestamp = datetime.fromisoformat(
                event_data["created_at"].replace('Z', '+00:00')
            ).astimezone(ZoneInfo("Asia/Shanghai"))
            entity._event_time = timestamp.strftime("%Y-%m-%d %H:%M:%S")
            entity._notify_time = timestamp.strftime("%H:%M:%S")
        await entity.async_update_ha_state(True)
        _LOGGER.debug(f"已更新设备事件状态: {entity}")
    except Exception as e:
        _LOGGER.error(f"更新门锁事件失败: {e}")

async def update_lock_status(entity, event_data):
    """更新门锁状态实体"""
    try:
        entity._event = event_data
        if "created_at" in event_data:
            timestamp = datetime.fromisoformat(
                event_data["created_at"].replace('Z', '+00:00')
            ).astimezone(ZoneInfo("Asia/Shanghai"))
            entity._event_time = timestamp.strftime("%Y-%m-%d %H:%M:%S")
            entity._notify_time = timestamp.strftime("%H:%M:%S")
        await entity.async_update_ha_state(True)
        _LOGGER.debug(f"已更新门锁状态: {entity}")
    except Exception as e:
        _LOGGER.error(f"更新门锁状态失败: {e}")

async def update_camera(entity, event_data):
    """更新相机实体"""
    try:
        await entity.update_from_event(event_data)
        await entity.async_update_ha_state(True)
        _LOGGER.debug("已更新相机状态和图片")
    except Exception as e:
        _LOGGER.error(f"更新相机状态失败: {e}")

async def stop_websocket_connection(websocket_task):
    """停止 WebSocket 连接任务。"""
    if not websocket_task:
        return
        
    try:
        websocket_task.cancel()
        await websocket_task
        _LOGGER.info("WebSocket 连接任务已成功停止")
    except asyncio.CancelledError:
        _LOGGER.info("WebSocket 连接任务被取消")
    except Exception as e:
        _LOGGER.error(f"停止 WebSocket 连接任务时发生错误: {e}")

async def process_message_queue(ws, queue):
    """处理消息队列中的请求"""
    try:
        while True:
            try:
                msg = await queue.get()
                if ws.closed:
                    _LOGGER.error("WebSocket已关闭,无法发送消息")
                    queue.task_done()
                    continue

                await ws.send_json(msg)
                _LOGGER.debug(f"消息队列发送消息: {msg}")
                queue.task_done()
                    
            except asyncio.CancelledError:
                _LOGGER.info("消息队列处理被取消")
                raise
            except Exception as e:
                _LOGGER.error(f"处理消息队列异常: {e}")
                if not queue.empty():
                    queue.task_done()
                
    except asyncio.CancelledError:
        _LOGGER.info("消息队列处理任务结束")
        raise
    finally:
        for fut in response_futures.values():
            if not fut.done():
                fut.cancel()
