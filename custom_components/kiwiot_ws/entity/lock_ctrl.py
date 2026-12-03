import logging
import base64

from homeassistant.components.text import TextEntity
from homeassistant.components.button import ButtonEntity
from ..const import DOMAIN, LOGGER_NAME
from ..conn.userinfo import create_mfa_token
import asyncio
from datetime import datetime
from ..conn.websocket import send_unlock_command

_LOGGER = logging.getLogger(f"{LOGGER_NAME}_{__name__}")

CMD_RMUNLK = 5132
CMD_CMDCACHE = 5638
CMD_DOORPW = 2063


def build_unlock_data(pk: str, uid: str, unlock: bool = True) -> str:
    """按官方H5协议本地生成开锁数据, 无需抓包"""
    def encode_array(values) -> str:
        return base64.urlsafe_b64encode(bytes(values)).decode()

    if not pk or not uid or uid == "unknown":
        return ""

    flag = 1 if unlock else 0
    if pk.startswith("1002"):
        uid_bytes = uid.encode()
        m = len(uid_bytes)
        inner = [0, m + 11, 0, 0, 0, flag, 0, m + 5]
        inner += [CMD_RMUNLK >> 8, CMD_RMUNLK & 0xFF]
        inner += [m + 2, flag, m] + list(uid_bytes)
        return encode_array([CMD_CMDCACHE >> 8, CMD_CMDCACHE & 0xFF] + inner)

    return encode_array([CMD_DOORPW >> 8, CMD_DOORPW & 0xFF, flag])


class KiwiLockPasswordInput(TextEntity):
    """密码输入实体，用于远程开锁验证"""
    def __init__(self, hass, lock_device, uid, device_id):
        self.hass = hass
        self._lock_device = lock_device
        self._device_id = device_id
        self._uid = uid
        self._attr_has_entity_name = True
        self._attr_unique_id = f"{DOMAIN}_{device_id}_password_input"
        self._attr_name = "远程开锁密码"
        self._attr_native_value = ""
        self._attr_mode = "password"  
        self._attr_native_max = 32
        self._attr_entity_category = None
        self._attr_translation_key = "password_input"
        self._attr_should_poll = False

    @property
    def icon(self):
        return "mdi:form-textbox-password"

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._device_id)},
        }

    async def async_set_value(self, value: str) -> None:
        """仅保存密码值"""
        _LOGGER.debug(f"收到开锁密码输入, 长度: {len(value or '')}")
        if not value or value.strip() == "":
            raise ValueError("密码不能为空")
        self._attr_native_value = value
        self.async_write_ha_state()

class KiwiLockPasswordConfirm(ButtonEntity):
    """确认按钮实体"""
    def __init__(self, hass, entry, lock_device, uid, device_id, password_entity, pk=""):
        self.hass = hass
        self._entry = entry
        self._lock_device = lock_device
        self._device_id = device_id
        self._uid = uid
        self._pk = pk
        self._password_entity = password_entity
        self._attr_has_entity_name = True
        self._attr_unique_id = f"{DOMAIN}_{device_id}_password_confirm"
        self._attr_name = "确认开锁"
        self._attr_entity_category = None
        self._attr_translation_key = "password_confirm"
        self._attr_should_poll = False
        self._last_press_time = None
        self._cooldown_period = 60  
        self._update_timer = None
    
    async def _schedule_update(self):
        """安排一个状态更新"""
        await asyncio.sleep(self._cooldown_period)
        self._last_press_time = None
        self.async_write_ha_state()

    @property
    def icon(self):
        return "mdi:lock-open-check"

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._device_id)},
        }

    @property
    def available(self) -> bool:
        """检查按钮是否可用(是否在冷却期)."""
        if self._last_press_time is None:
            return True
            
        elapsed = (datetime.now() - self._last_press_time).total_seconds()
        return elapsed >= self._cooldown_period

    async def async_press(self) -> None:
        """按钮按下时处理验证请求"""
        if not self.available:
            remaining = self._cooldown_period - (datetime.now() - self._last_press_time).total_seconds()
            raise ValueError(f"请等待 {int(remaining)} 秒后再试")

        password = self._password_entity._attr_native_value
        _LOGGER.info(
            f"确认开锁被按下: 设备={self._device_id}, 密码长度={len(password or '')}, "
            f"pk={self._pk or '空'}, uid={self._uid}"
        )
        if not password:
            raise ValueError("请先输入密码")
        unlock_data = build_unlock_data(self._pk, self._uid)
        if not unlock_data:
            raise ValueError("无法生成开锁数据, 请检查账号信息")

        domain_data = self.hass.data.get(DOMAIN, {})
        session = domain_data.get("session")

        if not all([session]):
            raise ValueError("无法获取必要组件")

        response = await create_mfa_token(
            self.hass,
            self._entry,
            self._uid,
            password,
            session
        )
        if not isinstance(response, dict):
            raise ValueError("开锁验证失败, 请检查远程开锁密码或 Client ID")

        if response.get("success"):
            _LOGGER.debug("开锁验证成功, 准备发送开锁指令")
            # 与旧版一致: 验证成功即进入冷却并清空输入框
            self._last_press_time = datetime.now()
            self._password_entity._attr_native_value = ""
            self._password_entity.async_write_ha_state()
            self.async_write_ha_state()
            #开锁ws
            send_token = response.get("data", {}).get("access_token", '')
            _LOGGER.debug(f"开锁数据: {unlock_data} (长度: {len(unlock_data)}), 设备: {self._device_id}")
            await send_unlock_command(self.hass, send_token, unlock_data, self._device_id)
            # 创建自动更新任务
            if self._update_timer:
                self._update_timer.cancel()
            self._update_timer = asyncio.create_task(self._schedule_update())
            return

        error = response.get("error") or {}
        raise ValueError(f"验证失败: {error.get('message') or '密码错误或客户端校验失败'} (状态码: {error.get('status', '未知')})")