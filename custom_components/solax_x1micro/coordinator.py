"""Data coordinator for the SolaX X1-Micro integration."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later

from .const import CONF_SERIAL_NUMBER, MQTT_TOPIC_DATA, MQTT_TOPIC_STATUS, OFFLINE_TIMEOUT_S
from .frame_decoder import decode_solax_frame

_LOGGER = logging.getLogger(__name__)


class SolaxCoordinator:
    """Manages MQTT subscriptions and holds the latest inverter data."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.serial_number: str = entry.data[CONF_SERIAL_NUMBER]
        self.data: dict[str, Any] = {}
        self.online: bool = False
        self._listeners: list[Callable[[], None]] = []
        self._unsub_data: Callable | None = None
        self._unsub_status: Callable | None = None
        self._unsub_offline_timer: Callable | None = None
        self._frames_ok: int = 0
        self._frames_error: int = 0

    async def async_setup(self) -> None:
        """Subscribe to MQTT topics."""
        topic_data = MQTT_TOPIC_DATA.format(self.serial_number)
        topic_status = MQTT_TOPIC_STATUS.format(self.serial_number)

        self._unsub_data = await mqtt.async_subscribe(
            self.hass,
            topic_data,
            self._on_data_message,
            encoding=None,  # receive raw bytes
        )
        self._unsub_status = await mqtt.async_subscribe(
            self.hass,
            topic_status,
            self._on_status_message,
        )
        _LOGGER.debug("Subscribed to MQTT topics: %s, %s", topic_data, topic_status)

    @callback
    def _reset_offline_timer(self) -> None:
        """Cancel any pending offline timer and start a fresh one."""
        if self._unsub_offline_timer is not None:
            self._unsub_offline_timer()
        self._unsub_offline_timer = async_call_later(
            self.hass, OFFLINE_TIMEOUT_S, self._on_offline_timeout
        )

    @callback
    def _on_offline_timeout(self, _now: Any) -> None:
        """Mark the inverter offline after a period of MQTT silence."""
        _LOGGER.debug(
            "No MQTT message in %d s — marking inverter offline", OFFLINE_TIMEOUT_S
        )
        self._unsub_offline_timer = None
        self.online = False
        self._notify_listeners()

    @callback
    def _on_data_message(self, msg: mqtt.ReceiveMessage) -> None:
        """Handle incoming binary data frame."""
        payload: bytes = msg.payload
        parsed = decode_solax_frame(payload)
        if parsed is None:
            self._frames_error += 1
            _LOGGER.debug(
                "Unrecognised frame on %s (len=%d) — skipped",
                msg.topic,
                len(payload),
            )
            self.data = {
                **self.data,
                "frames_ok": self._frames_ok,
                "frames_error": self._frames_error,
            }
            self._notify_listeners()
            return
        self._frames_ok += 1
        self.data = {
            **parsed,
            "frames_ok": self._frames_ok,
            "frames_error": self._frames_error,
        }
        self.online = True
        self._reset_offline_timer()
        _LOGGER.debug("Decoded SolaX frame: %s", parsed)
        self._notify_listeners()

    @callback
    def _on_status_message(self, msg: mqtt.ReceiveMessage) -> None:
        """Handle 'hello mqtt!' keepalive message."""
        _LOGGER.debug("SolaX status heartbeat on %s: %s", msg.topic, msg.payload)
        self.online = True
        self._reset_offline_timer()
        self._notify_listeners()

    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a listener that is called on data updates.

        Returns a callable that removes the listener.
        """
        self._listeners.append(listener)

        def remove_listener() -> None:
            self._listeners.remove(listener)

        return remove_listener

    def _notify_listeners(self) -> None:
        for listener in list(self._listeners):
            listener()

    @callback
    def async_unload(self) -> None:
        """Unsubscribe from MQTT topics."""
        if self._unsub_offline_timer is not None:
            self._unsub_offline_timer()
            self._unsub_offline_timer = None
        if self._unsub_data is not None:
            self._unsub_data()
            self._unsub_data = None
        if self._unsub_status is not None:
            self._unsub_status()
            self._unsub_status = None
