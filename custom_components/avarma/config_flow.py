"""Einrichtung über die Oberfläche."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector

from .const import (
    CONF_BATTERY_INVERT,
    CONF_BAUDRATE,
    CONF_DEVICE,
    CONF_MODELL,
    CONF_OUTDOOR_SENSOR,
    CONF_PAGES,
    CONF_PAGES_KNOWN,
    PAGES_V1,
    CONF_ROOM_SENSORS,
    CONF_WEATHER,
    CONF_ZUSATZ,
    PAGES,
    CONF_BATTERY_SENSOR,
    CONF_GRID_SENSOR,
    CONF_CLOCK_SYNC, CONF_DASHBOARD, CONF_NOTIFY, CONF_PROTOCOL, CONF_SCAN_INTERVAL, CONF_SLAVE, CONF_TECH_CODE, CONF_TECH_SWITCH,
    DEFAULT_PORT, DEFAULT_SCAN, DEFAULT_SLAVE, DOMAIN,
    CONF_STROM_AMPERE, CONF_STROM_LEISTUNG, CONF_STROM_QUELLE, CONF_STROM_ZAEHLER, CONF_VERGLEICH,
    CONF_WAERME_LEISTUNG, CONF_WAERME_QUELLE, CONF_WAERME_ZAEHLER, QUELLE_EXT, QUELLE_WP,
)
from .params import MODELLE, MODELL_STANDARD
from .modbus import (
    BAUDRATES, DEFAULT_BAUDRATE, PROTO_RTU_OVER_TCP, PROTO_SERIAL, PROTO_TCP, ModbusError, client_from_config,
    serial_ports,
)

PROTO_SEL = selector.SelectSelector(selector.SelectSelectorConfig(
    options=[PROTO_RTU_OVER_TCP, PROTO_TCP], translation_key="protocol", mode=selector.SelectSelectorMode.LIST))

_LOGGER = logging.getLogger(__name__)

QUELLE_SEL = selector.SelectSelector(selector.SelectSelectorConfig(
    options=[QUELLE_WP, QUELLE_EXT], translation_key="quelle", mode=selector.SelectSelectorMode.LIST))


async def _test(d: dict[str, Any]) -> str | None:
    client = client_from_config(d)
    try:
        vals = await client.read_holding(4354, 1)
        return None if vals else "cannot_connect"
    except ModbusError as err:
        if d.get(CONF_PROTOCOL) == PROTO_SERIAL:
            _LOGGER.warning("Serielle Verbindung zur Wärmepumpe fehlgeschlagen: %s", err)
            return "cannot_connect_serial"
        return "cannot_connect"
    finally:
        await client.close()


def _uid(d: dict[str, Any]) -> str:
    if d.get(CONF_PROTOCOL) == PROTO_SERIAL:
        return f"serial:{d[CONF_DEVICE]}:{d[CONF_SLAVE]}"
    return f"{d[CONF_HOST]}:{d[CONF_PORT]}:{d[CONF_SLAVE]}"


def _title(d: dict[str, Any]) -> str:
    return f"Avarma Wärmepumpe ({d[CONF_DEVICE] if d.get(CONF_PROTOCOL) == PROTO_SERIAL else d[CONF_HOST]})"


def _network_schema(d: dict[str, Any]) -> vol.Schema:
    proto = d.get(CONF_PROTOCOL)
    return vol.Schema({
        vol.Required(CONF_HOST, default=d.get(CONF_HOST, "")): str,
        vol.Required(CONF_PORT, default=d.get(CONF_PORT, DEFAULT_PORT)): vol.All(vol.Coerce(int), vol.Range(1, 65535)),
        vol.Required(CONF_SLAVE, default=d.get(CONF_SLAVE, DEFAULT_SLAVE)): vol.All(vol.Coerce(int), vol.Range(1, 247)),
        vol.Required(CONF_PROTOCOL, default=proto if proto in (PROTO_RTU_OVER_TCP, PROTO_TCP) else PROTO_RTU_OVER_TCP):
            PROTO_SEL,
    })


async def _serial_schema(hass, d: dict[str, Any]) -> vol.Schema:
    ports = await hass.async_add_executor_job(serial_ports)
    dev = d.get(CONF_DEVICE) or (ports[0] if ports else "")
    if dev and dev not in ports:
        ports = [dev, *ports]
    return vol.Schema({
        vol.Required(CONF_DEVICE, default=dev): selector.SelectSelector(selector.SelectSelectorConfig(
            options=ports, custom_value=True, mode=selector.SelectSelectorMode.DROPDOWN)),
        vol.Required(CONF_BAUDRATE, default=str(d.get(CONF_BAUDRATE, DEFAULT_BAUDRATE))): selector.SelectSelector(
            selector.SelectSelectorConfig(options=[str(b) for b in BAUDRATES], mode=selector.SelectSelectorMode.DROPDOWN)),
        vol.Required(CONF_SLAVE, default=d.get(CONF_SLAVE, DEFAULT_SLAVE)): vol.All(vol.Coerce(int), vol.Range(1, 247)),
    })


def _serial_input(user_input: dict[str, Any]) -> dict[str, Any]:
    return {**user_input, CONF_DEVICE: str(user_input[CONF_DEVICE]).strip(),
            CONF_BAUDRATE: int(user_input[CONF_BAUDRATE]), CONF_PROTOCOL: PROTO_SERIAL}


class AvarmaConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Verbindungsart wählen: RS485-Gateway im Netzwerk oder USB-RS485-Stick direkt am HA-Rechner."""
        return self.async_show_menu(step_id="user", menu_options=["network", "serial"])

    async def _create(self, step_id: str, data: dict[str, Any] | None, schema: vol.Schema) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if data is not None:
            await self.async_set_unique_id(_uid(data))
            self._abort_if_unique_id_configured()
            err = await _test(data)
            if err:
                errors["base"] = err
            else:
                return self.async_create_entry(title=_title(data), data=data)
        return self.async_show_form(step_id=step_id, data_schema=self.add_suggested_values_to_schema(schema, data or {}),
                                    errors=errors)

    async def async_step_network(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._create("network", user_input, _network_schema(user_input or {}))

    async def async_step_serial(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        data = _serial_input(user_input) if user_input is not None else None
        return await self._create("serial", data, await _serial_schema(self.hass, data or {}))

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Verbindung nachträglich ändern (auch Netzwerk ↔ USB) – Optionen und Zähler bleiben erhalten."""
        return self.async_show_menu(step_id="reconfigure", menu_options=["reconfigure_network", "reconfigure_serial"])

    async def _reconfigure(self, step_id: str, data: dict[str, Any] | None, schema_for) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if data is not None:
            uid = _uid(data)
            if uid != entry.unique_id:
                await self.async_set_unique_id(uid)
                self._abort_if_unique_id_configured()
            err = await _test(data)
            if err:
                errors["base"] = err
            else:
                return self.async_update_reload_and_abort(
                    entry, unique_id=uid, title=_title(data), data={**entry.data, **data})
        schema = await schema_for({**entry.data, **(data or {})})
        return self.async_show_form(step_id=step_id, data_schema=schema, errors=errors)

    async def async_step_reconfigure_network(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        async def schema(d):
            return _network_schema(d)
        return await self._reconfigure("reconfigure_network", user_input, schema)

    async def async_step_reconfigure_serial(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        data = _serial_input(user_input) if user_input is not None else None
        return await self._reconfigure("reconfigure_serial", data, lambda d: _serial_schema(self.hass, d))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return AvarmaOptionsFlow()


class AvarmaOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            uz = _uz_an(self.hass, self.config_entry)
            zaehler = user_input.pop(SEC_ZAEHLER, {}) or {}
            if uz and not (user_input.get(CONF_TECH_CODE) or "").strip():
                errors[CONF_TECH_CODE] = "uz_code_noetig"
            elif any(zaehler.get(q) == QUELLE_EXT and not zaehler.get(z)
                     for q, z in ((CONF_STROM_QUELLE, CONF_STROM_ZAEHLER), (CONF_WAERME_QUELLE, CONF_WAERME_ZAEHLER))):
                errors["base"] = "zaehler_noetig"
            else:
                return self.async_create_entry(data={**user_input, **zaehler, CONF_PAGES_KNOWN: list(PAGES)})
            user_input = {**user_input, **zaehler}
        o = {**self.config_entry.options, **(user_input or {})}
        known = o.get(CONF_PAGES_KNOWN) or PAGES_V1
        pages = [p for p in PAGES if p in o.get(CONF_PAGES, list(PAGES)) or p not in known]  # neue Seiten angehakt
        schema = vol.Schema({
            vol.Required(CONF_MODELL, default=o.get(CONF_MODELL, MODELL_STANDARD)): selector.SelectSelector(
                selector.SelectSelectorConfig(options=MODELLE, mode=selector.SelectSelectorMode.DROPDOWN)),
            vol.Optional(CONF_TECH_CODE, description={"suggested_value": o.get(CONF_TECH_CODE, "")}):
                selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)),
            vol.Required(CONF_TECH_SWITCH, default=o.get(CONF_TECH_SWITCH, False)): bool,
            vol.Optional(CONF_NOTIFY, description={"suggested_value": o.get(CONF_NOTIFY, "")}): str,
            vol.Required(CONF_CLOCK_SYNC, default=o.get(CONF_CLOCK_SYNC, True)): bool,
            vol.Required(CONF_DASHBOARD, default=o.get(CONF_DASHBOARD, True)): bool,
            vol.Required(CONF_PAGES, default=pages): selector.SelectSelector(
                selector.SelectSelectorConfig(options=[{"value": k, "label": v} for k, v in PAGES.items()],
                                              multiple=True, mode=selector.SelectSelectorMode.LIST)),
            vol.Required(CONF_SCAN_INTERVAL, default=o.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN)):
                vol.All(vol.Coerce(int), vol.Range(5, 120)),
            vol.Optional(CONF_GRID_SENSOR, description={"suggested_value": o.get(CONF_GRID_SENSOR)}):
                selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="power")),
            vol.Optional(CONF_BATTERY_SENSOR, description={"suggested_value": o.get(CONF_BATTERY_SENSOR)}):
                selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="power")),
            vol.Required(CONF_BATTERY_INVERT, default=o.get(CONF_BATTERY_INVERT, False)): bool,
            vol.Optional(CONF_OUTDOOR_SENSOR, description={"suggested_value": o.get(CONF_OUTDOOR_SENSOR)}):
                selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="temperature")),
            vol.Optional(CONF_ROOM_SENSORS, description={"suggested_value": o.get(CONF_ROOM_SENSORS)}):
                selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="temperature", multiple=True)),
            vol.Optional(CONF_WEATHER, description={"suggested_value": o.get(CONF_WEATHER) if CONF_WEATHER in o
                                                    else _wetter_vorschlag(self.hass)}):
                selector.EntitySelector(selector.EntitySelectorConfig(domain="weather")),
            vol.Optional(CONF_ZUSATZ, description={"suggested_value": o.get(CONF_ZUSATZ)}):
                selector.EntitySelector(selector.EntitySelectorConfig(domain=["switch", "input_boolean"])),
            vol.Required(SEC_ZAEHLER): section(_zaehler_schema(o), {"collapsed": not (
                o.get(CONF_STROM_QUELLE) == QUELLE_EXT or o.get(CONF_WAERME_QUELLE) == QUELLE_EXT or errors)}),
        })
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)


SEC_ZAEHLER = "zaehler"  # aufklappbarer Abschnitt „Eigene Zähler“ (Werte werden flach in den Optionen gespeichert)


def _zaehler_schema(o: dict) -> vol.Schema:
    """Womit gerechnet wird: Werte der WP oder eigene Zähler (Strom: Shelly EM, Modbus/SML; Wärmemengenzähler)."""
    energie = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="energy"))
    leistung = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="power"))
    ampere = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="current"))

    def opt(key, sel):
        return {vol.Optional(key, description={"suggested_value": o.get(key)}): sel}

    return vol.Schema({
        vol.Required(CONF_STROM_QUELLE, default=o.get(CONF_STROM_QUELLE, QUELLE_WP)): QUELLE_SEL,
        **opt(CONF_STROM_ZAEHLER, energie), **opt(CONF_STROM_LEISTUNG, leistung), **opt(CONF_STROM_AMPERE, ampere),
        vol.Required(CONF_WAERME_QUELLE, default=o.get(CONF_WAERME_QUELLE, QUELLE_WP)): QUELLE_SEL,
        **opt(CONF_WAERME_ZAEHLER, energie), **opt(CONF_WAERME_LEISTUNG, leistung),
        vol.Required(CONF_VERGLEICH, default=o.get(CONF_VERGLEICH, False)): bool,
    })


def _wetter_vorschlag(hass) -> str | None:
    """Vorschlag für die Wetter-Entität: Open-Meteo (für AT/DE am genauesten), sonst Met.no, sonst die erste vorhandene."""
    from homeassistant.helpers import entity_registry as er

    ents = [e for e in er.async_get(hass).entities.values() if e.domain == "weather" and not e.disabled_by]
    for platform in ("open_meteo", "met"):
        for e in ents:
            if e.platform == platform:
                return e.entity_id
    return ents[0].entity_id if ents else None


def _uz_an(hass, entry) -> bool:
    """Übergangszeit eingeschaltet oder noch nicht auf Normalwerte zurück?"""
    coord = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coord is None:
        return False
    uz = coord.uz
    return bool(uz.get("on") or uz.get("aktiv") or not uz.get("fertig", True))
