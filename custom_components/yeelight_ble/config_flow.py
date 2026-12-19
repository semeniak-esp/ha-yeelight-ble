"""Config flow for Yeelight Bluetooth lamps."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.components import bluetooth
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback

from .const import (
    CANDELA_FEEDBACK_KEEP_CONNECTED,
    CANDELA_FEEDBACK_POLL_INTERVAL,
    CANDELA_PAIR_WAIT,
    CONF_KEEP_CONNECTED,
    CONF_MODEL,
    CONF_POLL_INTERVAL,
    CONF_SNIFF,
    DEFAULT_KEEP_CONNECTED,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    PAIR_TIMEOUT,
)
from .device import CannotConnectError, NotPairedError, PairingFailedError, YeelightBleLamp
from .protocol import Model, model_from_name

_LOGGER = logging.getLogger(__name__)


class YeelightBleConfigFlow(ConfigFlow, domain=DOMAIN):
    """Discover and pair a lamp."""

    VERSION = 1

    def __init__(self) -> None:
        self._address: str | None = None
        self._name: str | None = None
        self._model: Model | None = None
        self._discovered: dict[str, tuple[str, Model]] = {}
        self._pair_task: asyncio.Task[None] | None = None
        self._pair_error = "unknown"
        self._failed_form_shown = False

    # ---------------------------------------------------------------- entry points

    async def async_step_bluetooth(
        self, discovery_info: bluetooth.BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Lamp found by Home Assistant's Bluetooth discovery."""
        model = model_from_name(discovery_info.name)
        if model is None:
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self._address = discovery_info.address
        self._name = f"Yeelight {model.value}"
        self._model = model
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_pair()
        self._set_confirm_only()
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders=self._placeholders(),
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick one of the lamps Home Assistant can hear."""
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            self._address = address
            self._name, self._model = self._discovered[address]
            return await self.async_step_pair()

        configured = self._async_current_ids(include_ignore=False)
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=True):
            model = model_from_name(info.name)
            if model is None or info.address in configured:
                continue
            self._discovered[info.address] = (f"Yeelight {model.value}", model)

        if not self._discovered:
            return self.async_abort(reason="no_devices_found")

        options = {
            address: f"{name} ({address})" for address, (name, _m) in self._discovered.items()
        }
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_ADDRESS): vol.In(options)}),
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The lamp forgot us (reset, or reached through another adapter)."""
        entry = self._get_reauth_entry()
        self._address = entry_data[CONF_ADDRESS]
        self._model = Model(entry_data[CONF_MODEL])
        self._name = entry.title
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_pair()
        return self.async_show_form(
            step_id="reauth_confirm", description_placeholders=self._placeholders()
        )

    # --------------------------------------------------------------------- pairing

    def _placeholders(self) -> dict[str, str]:
        return {
            "name": self._name or "",
            "address": self._address or "",
            "seconds": str(int(CANDELA_PAIR_WAIT if self._model is Model.CANDELA else PAIR_TIMEOUT)),
        }

    async def _async_pair(self) -> None:
        assert self._address and self._model
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self._address, connectable=True
        )
        if ble_device is None:
            self._pair_error = "not_found"
            raise CannotConnectError("not found")
        lamp = YeelightBleLamp(ble_device, self._model, keep_connected=False)
        timeout = CANDELA_PAIR_WAIT if lamp.write_only else PAIR_TIMEOUT
        detach = None
        if lamp.write_only:
            # With the HCI monitor the Candela's pairing answer can be read,
            # so setup continues as soon as the lamp confirms.
            from . import async_monitor_attach  # noqa: PLC0415 - avoid import cycle

            detach = async_monitor_attach(self.hass, lamp)
        try:
            await lamp.pair(timeout)
        except NotPairedError:
            self._pair_error = "not_paired"
            raise
        except PairingFailedError:
            self._pair_error = "pair_refused"
            raise
        except CannotConnectError:
            self._pair_error = "cannot_connect"
            raise
        finally:
            await lamp.disconnect()
            if detach is not None:
                detach()

    async def async_step_pair(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._pair_task is None:
            self._pair_task = self.hass.async_create_task(self._async_pair())
        if not self._pair_task.done():
            progress_action = "pair_candela" if self._model is Model.CANDELA else "pair_bedside"
            return self.async_show_progress(
                step_id="pair",
                progress_action=progress_action,
                progress_task=self._pair_task,
                description_placeholders=self._placeholders(),
            )
        task, self._pair_task = self._pair_task, None
        try:
            task.result()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Pairing failed", exc_info=True)
            return self.async_show_progress_done(next_step_id="pair_failed")
        return self.async_show_progress_done(next_step_id="finish")

    async def async_step_pair_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        # HA enters this step from the progress screen with empty input; only a
        # submit of the error form shown below means "try again".
        if user_input is not None and self._failed_form_shown:
            self._failed_form_shown = False
            return await self.async_step_pair()
        self._failed_form_shown = True
        return self.async_show_form(
            step_id="pair_failed",
            errors={"base": self._pair_error},
            description_placeholders=self._placeholders(),
        )

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        data = {CONF_ADDRESS: self._address, CONF_MODEL: self._model.value}
        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(self._get_reauth_entry(), data=data)
        return self.async_create_entry(title=self._name, data=data)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> YeelightBleOptionsFlow:
        return YeelightBleOptionsFlow()


class YeelightBleOptionsFlow(OptionsFlow):
    """Connection and polling options."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        model = Model(self.config_entry.data[CONF_MODEL])
        options = self.config_entry.options
        lamp = getattr(self.config_entry, "runtime_data", None)
        feedback = bool(lamp and lamp.lamp.has_feedback)
        keep_default = DEFAULT_KEEP_CONNECTED[model]
        poll_default = DEFAULT_POLL_INTERVAL[model]
        if model is Model.CANDELA and feedback:
            keep_default = CANDELA_FEEDBACK_KEEP_CONNECTED
            poll_default = CANDELA_FEEDBACK_POLL_INTERVAL
        schema: dict[Any, Any] = {}
        if model is Model.CANDELA:
            schema[vol.Required(CONF_SNIFF, default=options.get(CONF_SNIFF, True))] = bool
        schema[
            vol.Required(
                CONF_KEEP_CONNECTED, default=options.get(CONF_KEEP_CONNECTED, keep_default)
            )
        ] = bool
        schema[
            vol.Required(CONF_POLL_INTERVAL, default=options.get(CONF_POLL_INTERVAL, poll_default))
        ] = vol.All(vol.Coerce(int), vol.Range(min=0, max=3600))
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))
