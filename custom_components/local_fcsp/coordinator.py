import logging
import json
from datetime import timedelta
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as hass_dt

_LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data cleaning helpers
# ---------------------------------------------------------------------------

def real_inverter_connected(inverter_info: dict) -> bool:
    """Check if the inverter is real or the FCSP's built-in placeholder.
    The FCSP reports a dummy inverter with vendor='Supreme Electronics' and
    model='Star' when no Home Integration System is physically attached.
    Any other vendor/model combination is treated as a real inverter.
    """
    if not inverter_info or not isinstance(inverter_info, dict):
        return False
    vendor = (inverter_info.get("vendor") or "").strip().lower()
    model = (inverter_info.get("model") or "").strip().lower()
    return not (vendor == "supreme electronics" and model == "star")


def normalize_inverter_states(inverter_info_list):
    """Convert legacy string inverter states to numeric codes."""
    str_to_num = {"not ready": 0, "inverter active": 5}
    for inv in inverter_info_list:
        state = inv.get("state")
        if isinstance(state, str):
            normalized = state.replace("_", " ").strip().lower()
            inv["state"] = str_to_num.get(normalized, state)
    return inverter_info_list


def clean_string(value):
    return value.replace("\x00", "").strip() if isinstance(value, str) else value


def firmware_to_hex_string(firmware_str):
    try:
        firmware_bytes = firmware_str.encode("latin1").decode("unicode_escape").encode("latin1")
        return " ".join(f"{b:02X}" for b in firmware_bytes)
    except Exception as e:
        _LOGGER.warning("Error converting firmware to hex: %s", e)
        return clean_string(firmware_str)


def firmware_string_to_version(firmware_str):
    try:
        firmware_bytes = firmware_str.encode("latin1").decode("unicode_escape").encode("latin1")
        if len(firmware_bytes) >= 3:
            return f"{firmware_bytes[0]}.{firmware_bytes[1]}.{firmware_bytes[2]}"
    except Exception as e:
        _LOGGER.warning("Error parsing firmware version: %s", e)
    return clean_string(firmware_str)


def clean_inverter_info_list(raw_list):
    cleaned = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        cleaned_item = {}
        for k, v in item.items():
            if k == "firmware" and isinstance(v, str):
                cleaned_item[k] = firmware_string_to_version(v)
                cleaned_item["firmware_hex"] = firmware_to_hex_string(v)
            elif isinstance(v, str):
                cleaned_item[k] = clean_string(v)
            else:
                cleaned_item[k] = v
        cleaned.append(cleaned_item)
    return cleaned


def interpret_inverter_state(inverter_info):
    """Return human-readable inverter state."""
    if not inverter_info:
        return None
    try:
        state = int(inverter_info[0].get("state"))
    except Exception:
        state = inverter_info[0].get("state")
    return {
        0: "Inverter Off",
        1: "Preparing To Power Home",
        # Must match INVERTER_STATE_OPTIONS in sensor.py exactly — this is an ENUM-typed
        # sensor, so any label returned here that isn't in that fixed list crashes
        # async_write_ha_state on every update (same failure mode as the charger status
        # ENUM crash; see interpret_charger_status() above and CHANGELOG for the incident
        # that one caused). "Inverter Standby" was renamed from "State 3" in sensor.py at
        # some point without this side being updated to match — found 2026-08-16 by
        # cross-checking every return value here against the approved options list.
        3: "Inverter Standby",
        5: "Powering Home",
    }.get(state, "Unknown State")


def interpret_charger_status(charger_info, inverter_info):
    """Return human-readable charger state, considering inverter info."""
    if not charger_info:
        return None
    state = charger_info.get("state")
    if state == "CS00":
        return "Idle"
    if state == "CS01":
        return "Vehicle Connected"
    if state == "CS02":
        if inverter_info:
            try:
                inv_state = int(inverter_info[0].get("state"))
            except Exception:
                inv_state = inverter_info[0].get("state")
            return {
                0: "Charging Vehicle",
                1: "Preparing To Power Home",
                5: "Powering Home",
            }.get(inv_state, "Power Transferring")
        return "Power Transferring"
    if state and state.startswith("CF"):
        # NOTE: deliberately returns the bare label, not f"Charger Fault ({state})".
        # This value feeds an ENUM-typed sensor (see sensor.py's CHARGER_STATE_OPTIONS),
        # which requires an exact match against a fixed options list — any CFxx code baked
        # into the string here would fail that match and crash async_write_ha_state on every
        # update while a fault is active (confirmed live 2026-08-14, 40 occurrences in one
        # session). The raw code is preserved separately via LocalFCSPSensor.extra_state_attributes.
        return "Charger Fault"
    return state or "Unknown"


# ---------------------------------------------------------------------------
# Commissioning status codes (config_status / /api/v1/configstatus)
# ---------------------------------------------------------------------------
#
# NOT currently surfaced as a sensor — documented here as a validated reference for a future
# "Commissioning Status" sensor, same pattern as interpret_charger_status()/
# interpret_inverter_state() above. See fcsp-re findings/15 for the full investigation this
# came out of (2026-08-14).
#
# Read directly from the device's own save_commissionstatus() comment block in views.py. This
# is the device's persisted provisioning status (/home/root/wifi/commission_code), served
# verbatim by this endpoint — very plausibly what the Ford Charge Station Pro Setup app itself
# checks to decide whether it's talking to a properly-provisioned charger, independent of
# FordPass (cloud-routed, doesn't touch this).
#
# CE012 ("Exception description") is a generic catch-all written by 10+ separate unguarded
# exception handlers across the device's own views.py — any unrelated backend hiccup can
# clobber this status with CE012, and nothing ordinary writes a good value back afterward
# (that only happens inside an actual registration/wlan-config flow). A persistently CE012
# reading here doesn't necessarily mean anything is currently wrong — it may just be stale
# from a past failure. Confidence: validated (read directly from device source, 2026-08-14).
COMMISSION_STATUS_CODES = {
    "CE002": "Invalid commissioning information",
    "CE010": "Unable to connect to router — verify SSID and password",
    "CE011": "Connected to router but could not acquire IP address",
    "CE012": "Exception description (generic error)",
    "CE013": "Invalid registration data provided",
    "CE014": "Invalid device information",
    "CE015": "Invalid product code",
    "CE016": "Unable to match the username provided",
    "CE017": "Invalid email address",
    "CE018": "Charger has already been registered",
    "CS001": "Commissioning initiated",
    "CS005": "Connected to internet",
    "CS010": "Commissioning successful",
}


def dump_json(data):
    """Pretty-print JSON for debug sensors."""
    try:
        return json.dumps(data, indent=2)
    except Exception as e:
        _LOGGER.error("Error dumping JSON: %s", e)
        return "Error dumping JSON"


def format_elapsed_time(dt_obj):
    """Return a human-readable elapsed time from a datetime object."""
    if not dt_obj:
        return None
    try:
        seconds = int((hass_dt.utcnow() - hass_dt.as_utc(dt_obj)).total_seconds())
        if seconds < 0:
            return "just now"
        if seconds < 60:
            return f"{seconds} second{'s' if seconds != 1 else ''} ago"
        if seconds < 3600:
            return f"{seconds // 60} minute{'s' if seconds // 60 != 1 else ''} ago"
        if seconds < 86400:
            return f"{seconds // 3600} hour{'s' if seconds // 3600 != 1 else ''} ago"
        return f"{seconds // 86400} day{'s' if seconds // 86400 != 1 else ''} ago"
    except Exception as e:
        _LOGGER.error("Error formatting elapsed time: %s", e)
        return None


class FcspDataUpdateCoordinator(DataUpdateCoordinator):
    """Coordinator for FCSP data."""

    def __init__(self, hass, config_entry, fcsp, cache_store, cached_data, scan_interval):
        super().__init__(
            hass,
            _LOGGER,
            name="FCSP Coordinator",
            update_interval=timedelta(seconds=scan_interval),
        )
        self._fcsp = fcsp
        self._base_interval = timedelta(seconds=scan_interval)
        self._cache_store = cache_store
        self._last_update_dt = None
        self._fail_count = 0
        self._offline = False
        self.data = cached_data or {}

        # Determine HIS attachment from cached data on startup
        cached_inverters = self.data.get("inverter_info") or []
        self._home_integration_attached = any(
            real_inverter_connected(inv) for inv in cached_inverters
        )

    async def _async_update_data(self):
        """Fetch all endpoints, clean inverter data, cache, and return."""
        import asyncio
        loop = asyncio.get_running_loop()
        try:
            # Reuse the JWT from setup; fcsp-api refreshes it on expiry and re-logs in on 401.
            # Logging in on every poll is needless load on the device's web server.
            if not self._fcsp.access_token:
                await loop.run_in_executor(None, self._fcsp.connect)

            # GET-only polling. POST /api/v1/networkinfo is deliberately NOT called: it belongs
            # to the device's Wi-Fi commissioning API, and on a Wi-Fi-connected unit the charger
            # dropped off Wi-Fi within ~30 s of the first poll that included it (twice), the
            # second time losing its saved network. The same login + these three GETs ran
            # without a disconnect. Its only consumer was the "Raw Network Info" debug sensor.
            charger_info  = await loop.run_in_executor(None, self._fcsp.get_charger_info)
            config_status = await loop.run_in_executor(None, self._fcsp.get_config_status)
            inverter_info = await loop.run_in_executor(None, self._fcsp.get_inverter_info)

            # chargerinfo includes the station's setup passcode. Drop it before it can reach
            # the on-disk cache, the Raw Charger Data debug sensor, or entity attributes.
            if isinstance(charger_info, dict):
                charger_info.pop("passcode", None)

            inverter_info = normalize_inverter_states(inverter_info or [])
            inverter_info = clean_inverter_info_list(inverter_info)
            real_inverters = [inv for inv in inverter_info if real_inverter_connected(inv)]

            self.home_integration_attached = bool(real_inverters)
            self._fail_count = 0
            self._offline = False
            self.update_interval = self._base_interval
            self._last_update_dt = hass_dt.utcnow()

            fresh_data = {
                "charger_info":  charger_info,
                "inverter_info": real_inverters if real_inverters else None,
                "config_status": config_status,
            }

            if self._cache_store:
                await self._cache_store.save(fresh_data)

            _LOGGER.debug(
                "FCSP data fetched (inverter_count=%s). Keys: %s",
                len(real_inverters),
                list(fresh_data.keys()),
            )
            return fresh_data

        except Exception as e:
            self._fail_count += 1
            if self._fail_count >= 3:
                self._offline = True
                # Back off while the device is unreachable (it can take 3-5 min to boot its
                # web server): double the interval per failure, capped at 15 min.
                self.update_interval = min(
                    self._base_interval * 2 ** (self._fail_count - 2),
                    max(self._base_interval, timedelta(minutes=15)),
                )
            _LOGGER.warning(
                "FCSP fetch failed (%d): %s — using cached data if available",
                self._fail_count,
                e,
            )
            if self.data:
                cached_inverters = self.data.get("inverter_info") or []
                self.home_integration_attached = any(
                    real_inverter_connected(inv) for inv in cached_inverters
                )
                return self.data
            raise

    @property
    def home_integration_attached(self) -> bool:
        return self._home_integration_attached

    @home_integration_attached.setter
    def home_integration_attached(self, value: bool):
        self._home_integration_attached = value

    @property
    def offline(self) -> bool:
        return self._offline

    @property
    def consecutive_failures(self) -> int:
        return self._fail_count

    def get_inverter_state_raw(self) -> int:
        inv_info = (self.data or {}).get("inverter_info") or []
        if inv_info:
            raw = inv_info[0].get("state", 0)
            try:
                return int(raw)
            except Exception:
                normalized = str(raw).replace("_", " ").strip().lower()
                return 0 if normalized in ("not ready", "0", "off", "inverter off") else 1
        return 0

    def is_power_cut_active(self) -> bool:
        raw = self.get_inverter_state_raw()
        _LOGGER.debug(
            "Checking power cut: raw inverter state=%s, active=%s", raw, raw != 0
        )
        return raw != 0
