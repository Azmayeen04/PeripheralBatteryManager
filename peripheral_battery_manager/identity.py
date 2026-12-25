"""Conservative, explicit physical-device identity rules.

Windows often creates several devnodes for one peripheral (for example HFP and
AVRCP audio services).  This module contains only user-confirmed aliases and
normalization rules; it deliberately does not merge devices merely because two
names look vaguely similar.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5

from .models import DeviceKind


@dataclass(frozen=True)
class DeviceIdentity:
    identity_key: str
    display_name: str
    kind: DeviceKind
    service_only: bool = False


# Explicit aliases based on the duplicate list confirmed by the user.  Each alias
# represents one physical peripheral across its Bluetooth and receiver names.
_KNOWN_ALIASES: dict[str, tuple[str, str, DeviceKind]] = {
    # Keyboard: Bluetooth pairing name and receiver-side product name.
    "ajazz ak820 pro": ("ajazz-ak820-pro", "AJAZZ AK820 Pro", DeviceKind.KEYBOARD),
    "ak820 5.1-1": ("ajazz-ak820-pro", "AJAZZ AK820 Pro", DeviceKind.KEYBOARD),
    # Mouse: the Bluetooth and 2.4G names identify the same VXE R1.
    "vxe r1 nk": ("vxe-r1", "VXE R1 NK", DeviceKind.MOUSE),
    "vxe r1 bt": ("vxe-r1", "VXE R1 NK", DeviceKind.MOUSE),
    "vxe ri nk": ("vxe-r1", "VXE R1 NK", DeviceKind.MOUSE),
    "vxe ri bt": ("vxe-r1", "VXE R1 NK", DeviceKind.MOUSE),
    # Earbuds: Windows sometimes changes spacing in the friendly name.
    "qcy t13 pro": ("qcy-t13-pro", "QCY T13 Pro", DeviceKind.EARBUDS),
    "qcy t 13 pro": ("qcy-t13-pro", "QCY T13 Pro", DeviceKind.EARBUDS),
    "qcyt13 pro": ("qcy-t13-pro", "QCY T13 Pro", DeviceKind.EARBUDS),
    # The Nova 2 Lite presents itself as a generic DS4-compatible controller in BT mode.
    "wireless controller": ("gamesir-nova-2-lite", "GameSir Nova 2 Lite", DeviceKind.CONTROLLER),
    "gamesir nova 2 lite": ("gamesir-nova-2-lite", "GameSir Nova 2 Lite", DeviceKind.CONTROLLER),
}

_HID_DRIVER_ALIASES: dict[str, tuple[str, str, DeviceKind]] = {
    "vxe-r1-nk-2_4g": ("vxe-r1", "VXE R1 NK", DeviceKind.MOUSE),
    "ajazz-ak820-pro-sonix-2_4g": ("ajazz-ak820-pro", "AJAZZ AK820 Pro", DeviceKind.KEYBOARD),
    "gamesir-nova-2-lite-2_4g": ("gamesir-nova-2-lite", "GameSir Nova 2 Lite", DeviceKind.CONTROLLER),
}


def normalize_name(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value)).replace("’", "'").replace("`", "'")
    text = re.sub(r"\s+", " ", text.strip().casefold())
    # These two names are commonly rendered with a capital I instead of numeral 1.
    text = re.sub(r"^vxe\s+ri(?=\s)", "vxe r1", text)
    return text


def is_avrcp_transport(name: str) -> bool:
    normalized = normalize_name(name)
    return normalized == "avrcp transport" or normalized.endswith(" avrcp transport")


def strip_avrcp_suffix(name: str) -> tuple[str, bool]:
    normalized = normalize_name(name)
    suffix = " avrcp transport"
    if normalized.endswith(suffix):
        # Retain original casing/spacing in the remaining display name.
        base = re.sub(r"\s+avrcp\s+transport\s*$", "", str(name), flags=re.IGNORECASE).strip()
        return base, True
    if normalized == "avrcp transport":
        return "", True
    return str(name).strip(), False


def _known_alias(name: str) -> DeviceIdentity | None:
    normalized = normalize_name(name)
    alias = _KNOWN_ALIASES.get(normalized)
    if alias is None:
        return None
    alias_id, display_name, kind = alias
    return DeviceIdentity("known:" + alias_id, display_name, kind)


def hid_identity_for_driver(driver_id: str) -> DeviceIdentity | None:
    alias = _HID_DRIVER_ALIASES.get(driver_id)
    if alias is None:
        return None
    alias_id, display_name, kind = alias
    return DeviceIdentity("known:" + alias_id, display_name, kind)


def _guess_kind(name: str) -> DeviceKind:
    value = normalize_name(name)
    if "phone" in value:
        return DeviceKind.PHONE
    # Prefer explicit in-ear model cues even when the friendly name also
    # contains generic "headphones" wording (common on Sony WF listings).
    if any(token in value for token in (
        "earbud", "ear fun", "earfun", "buds", "qcy", "t13", "airpod", "tws",
        "freebuds", "free buds", "enco", "pixel buds", "galaxy buds", "nothing ear",
        "soundpeats", "wf-1000", "wf 1000", "redmi buds", "oneplus buds",
        "liberty air", "liberty 4", "jabra elite", "true wireless",
    )):
        return DeviceKind.EARBUDS
    if any(token in value for token in ("headset", "headphone", " h3", "h3", "wh-")):
        return DeviceKind.HEADSET
    if any(token in value for token in ("keyboard", "keys", "ak820", "ajazz")):
        return DeviceKind.KEYBOARD
    if any(token in value for token in ("mouse", "vxe", "atk", "razer", "logitech")):
        return DeviceKind.MOUSE
    if any(token in value for token in ("controller", "gamepad", "gamesir", "xbox", "dualsense")):
        return DeviceKind.CONTROLLER
    return DeviceKind.OTHER


def bluetooth_identity(name: str, *, audio_profile: bool = False) -> DeviceIdentity | None:
    """Return physical-device identity; audio profiles prevent audio devices being OTHER.

    Bluetooth's Hands-Free Audio Gateway node proves that Windows exposed an
    audio/headset profile, but it does not distinguish earbuds from over-ear
    headphones. In the absence of a model-name cue, classify that ambiguous
    audio device as HEADSET instead of guessing that it is an earbud.
    """
    base_name, service_only = strip_avrcp_suffix(name)
    if service_only or not base_name:
        return None
    known = _known_alias(base_name)
    if known is not None:
        return known
    # Keep the established name-derived identity format so existing device IDs
    # remain stable across releases. Device category uses general name cues only;
    # saved records retain their previously established category when rediscovered.
    kind = _guess_kind(base_name)
    if kind == DeviceKind.OTHER and audio_profile:
        kind = DeviceKind.HEADSET
    return DeviceIdentity(
        "windows-bluetooth-name:" + normalize_name(base_name),
        base_name,
        kind,
    )


def persisted_name_identity(name: str) -> DeviceIdentity | None:
    """Classify only known aliases and AVRCP ghosts during DB migration."""
    base_name, is_service = strip_avrcp_suffix(name)
    if not base_name:
        return None
    known = _known_alias(base_name)
    if known is not None:
        return known
    if is_service:
        # AVRCP nodes are services of their parent-friendly-name device, not
        # independent peripherals. The base name maps to the v0.4.1 BT ID.
        return DeviceIdentity(
            "windows-bluetooth-name:" + normalize_name(base_name),
            base_name,
            _guess_kind(base_name),
            service_only=True,
        )
    return None


def stable_device_id(identity_key: str) -> str:
    return str(uuid5(NAMESPACE_URL, "peripheral-battery-manager:device:" + identity_key))


def stable_endpoint_id(identity_key: str) -> str:
    return str(uuid5(NAMESPACE_URL, "peripheral-battery-manager:endpoint:" + identity_key))
