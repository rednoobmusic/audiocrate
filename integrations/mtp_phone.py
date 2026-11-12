"""Android phones, and other players that speak MTP, through GVfs: no adb, no developer options, no setup on the phone.

The phone only has to be unlocked with its USB mode set to File transfer (the notification the phone shows when it is
plugged in). GVfs then makes the phone's storage a folder (afc: for iPhones, mtp: here) that plain os calls read and
write. Looking for a phone costs nothing when no phone is in file transfer mode: the USB tree is read first, and
`gio mount -li` is asked only when something there speaks MTP. There is no Qt in here.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import quote, unquote

import idevice

GVFS_ROOT = idevice.GVFS_ROOT
UNLOCK_HINT = ("Unlock the phone, then pull down its notifications and set the USB mode to File transfer. "
               "Some phones ask for this each time they are plugged in.")
_USB = Path('/sys/bus/usb/devices')
_listing = {'at': 0.0, 'names': {}}                     # gio's answer, kept for a few seconds


def available() -> bool:
    return bool(shutil.which('gio'))


def _speaks_mtp() -> bool:
    """Is any USB device offering an MTP interface? Read from sysfs, so it is free. True when the tree cannot be read."""
    try:
        for d in _USB.iterdir():
            if ':' not in d.name:
                continue
            try:
                if 'mtp' in (d / 'interface').read_text(errors='replace').lower():
                    return True
                if (d / 'bInterfaceClass').read_text().strip() == '06' and (d / 'bInterfaceSubClass').read_text().strip() == '01':
                    return True
            except OSError:
                continue
        return False
    except OSError:
        return True


def _names() -> dict[str, str]:
    """{host: the name the phone gives itself} for every MTP volume gio knows, mounted or not. The environment is left
    alone on purpose: the volume monitor that knows about phones is the one a mount helper switches off."""
    now = time.monotonic()
    if now - _listing['at'] < 8:
        return _listing['names']
    names = {}
    try:
        out = subprocess.run(['gio', 'mount', '-li'], capture_output=True, text=True, timeout=10,
                             stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.TimeoutExpired):
        out = ''
    for block in re.split(r'^(?=Volume\(\d+\): )', out, flags=re.M):
        m = re.match(r'Volume\(\d+\): (.*)', block)
        h = re.search(r'activation_root=mtp://([^/\s]+)/', block)
        if m and h:
            names[unquote(h.group(1))] = m.group(1).strip()
    _listing.update(at=now, names=names)
    return names


def _storage(mount: Path) -> Path | None:
    """The folder of the phone's own storage below the mount: 'Internal shared storage' or whatever it is called there."""
    try:
        subs = sorted(p for p in mount.iterdir() if p.is_dir())
    except OSError:
        return None
    return next((p for p in subs if 'internal' in p.name.lower()), subs[0] if subs else None)


def found() -> list[dict]:
    """[{'host', 'name', 'mount': the storage folder or None while the phone is not open, 'uri'}]."""
    if not available():
        return []
    mounted = {}
    try:
        for e in os.listdir(GVFS_ROOT):
            m = re.fullmatch(r'mtp:host=(.+)', e)
            if m:
                mounted[unquote(m.group(1))] = GVFS_ROOT / e
    except OSError:
        pass
    names = _names() if (mounted or _speaks_mtp()) else {}
    out = []
    for host in sorted(set(mounted) | set(names)):
        out.append({'host': host, 'name': names.get(host) or host.replace('_', ' '),
                    'mount': _storage(mounted[host]) if host in mounted else None,
                    'uri': 'mtp://%s/' % quote(host)})
    return out


def mount(host: str, wait: float = 6.0) -> tuple[bool, str]:
    """Open the phone. (True, '') or (False, a sentence)."""
    rc, _, err = idevice._run(['gio', 'mount', 'mtp://%s/' % quote(host)], 40)
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if (GVFS_ROOT / ('mtp:host=' + host)).exists() or any(f['host'] == host and f['mount'] for f in found()):
            return True, ''
        time.sleep(0.3)
    why = err.strip().splitlines()[-1] if err.strip() else ''
    return False, "The phone could not be opened. %s %s" % (why, UNLOCK_HINT)


def unmount(host: str) -> tuple[bool, str]:
    rc, _, err = idevice._run(['gio', 'mount', '-u', 'mtp://%s/' % quote(host)], 20)
    return rc == 0, err.strip()


def capacity(path: Path) -> tuple[int, int]:
    """(total, free) bytes of the phone's storage, (0, 0) when it will not say."""
    rc, out, _ = idevice._run(['gio', 'info', '-a', 'filesystem::size,filesystem::free', str(path)], 10)
    n = {k: int(v) for k, v in re.findall(r'filesystem::(size|free):\s*(\d+)', out)}
    return n.get('size', 0), n.get('free', 0)
