"""Android phones, the Pixel included, through adb: found, listed and written without a mount.

adb is the way in because it works over USB and over Wi-Fi alike and needs no file transfer mode on the phone, only
USB debugging (Settings, System, Developer options) and one "Allow this computer" tap. Every call has a timeout and none
of them goes through a local shell. Nothing on the phone is changed except by push, which writes the file it is given
at the path it is given. There is no Qt in here.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import threading
import time

import idevice
import plat_proc

INSTALL_HINT = "Install adb (the package android-tools or adb) to send music to an Android phone."
ALLOW_HINT = ("Unlock the phone and tap Allow on the question that appears. If it does not, turn USB debugging off "
              "and on again in Developer options.")
USB_DEBUGGING_HINT = "Turn on USB debugging in Settings, System, Developer options, then plug the phone in."
SHARED = '/sdcard'                    # the phone's own storage as every app and adb see it
_STATES = {'device': 'ready', 'unauthorized': 'unauthorized', 'offline': 'offline'}


def exe() -> str:
    return shutil.which('adb') or ''


def available() -> bool:
    return bool(exe())


def _adb(serial: str, args: list[str], timeout: float = 15, limit: int = 8 << 20) -> tuple[int, str, str]:
    return idevice._run([exe()] + (['-s', serial] if serial else []) + args, timeout, limit)


def _shell(serial: str, argv: list[str], timeout: float = 15, limit: int = 8 << 20) -> tuple[int, str, str]:
    """Run a command on the phone. adb joins what it gets into one string for the phone's shell, so each word is quoted."""
    return _adb(serial, ['shell', shlex.join(argv)], timeout, limit)


def list_devices() -> list[dict]:
    """The phones adb sees: [{'serial': how adb names it now, 'state': 'ready'|'unauthorized'|'offline', 'usb': bool,
    'model': the model adb reports}]. A phone on USB and on Wi-Fi at once is listed twice, so callers match by id()."""
    if not available():
        return []
    rc, out, _ = idevice._run([exe(), 'devices', '-l'], 10)
    found = []
    for line in out.splitlines()[1:] if rc == 0 else []:
        parts = line.split()
        if len(parts) < 2 or parts[1] not in _STATES:
            continue
        fields = dict(p.split(':', 1) for p in parts[2:] if ':' in p)
        found.append({'serial': parts[0], 'state': _STATES[parts[1]], 'usb': 'usb' in fields,
                      'model': fields.get('model', '').replace('_', ' ')})
    return found


def _prop(serial: str, name: str) -> str:
    rc, out, _ = _shell(serial, ['getprop', name], 8)
    return out.strip() if rc == 0 else ''


def info(serial: str) -> dict:
    """What a ready phone says about itself: its own serial number (the same over USB and Wi-Fi), name, maker, model
    and Android version."""
    model = _prop(serial, 'ro.product.model')
    rc, out, _ = _shell(serial, ['settings', 'get', 'global', 'device_name'], 8)
    name = out.strip() if rc == 0 and out.strip() not in ('', 'null') else model
    return {'id': _prop(serial, 'ro.serialno') or serial, 'name': name or 'Android phone', 'model': model,
            'vendor': _prop(serial, 'ro.product.manufacturer').title(), 'android': _prop(serial, 'ro.build.version.release')}


def storage(serial: str) -> tuple[int, int]:
    """(total, free) bytes of the phone's shared storage, (0, 0) when it will not say."""
    rc, out, _ = _shell(serial, ['df', '-k', SHARED], 8)
    rows = out.strip().splitlines()
    if rc != 0 or len(rows) < 2:
        return 0, 0
    cols = rows[-1].split()
    try:
        return int(cols[1]) * 1024, int(cols[3]) * 1024
    except (IndexError, ValueError):
        return 0, 0


def remote_files(serial: str, folder: str) -> dict[str, int]:
    """Every file below the phone's folder as {path below it: size in bytes}. An empty or missing folder is {}."""
    rc, out, _ = _shell(serial, ['find', folder, '-type', 'f', '-exec', 'stat', '-c', '%s\t%n', '{}', '+'], 60)
    files = {}
    for line in out.splitlines() if rc == 0 else []:
        size, _, path = line.partition('\t')
        if size.isdigit() and path.startswith(folder):
            files[path[len(folder):].lstrip('/')] = int(size)
    return files


def make_folder(serial: str, folder: str) -> bool:
    return _shell(serial, ['mkdir', '-p', folder], 15)[0] == 0


def _transfer(serial: str, args: list[str], cancel: threading.Event, tick=None) -> str:
    """adb push or pull, stopped as soon as cancel is set. Returns '' when it worked, else why not."""
    try:
        p = subprocess.Popen([exe(), '-s', serial] + args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, **plat_proc.popen_kwargs(group=False))
    except OSError as e:
        return str(e)
    with idevice._live_lock:
        idevice._live.add(p)
    try:
        while True:
            try:
                out, _ = p.communicate(timeout=0.3)
                break
            except subprocess.TimeoutExpired:
                if cancel.is_set():
                    p.kill()
                    p.wait()
                    return 'stopped'
                if tick:
                    tick()
    finally:
        with idevice._live_lock:
            idevice._live.discard(p)
    text = (out or b'').decode('utf-8', 'replace').strip()
    if p.returncode == 0:
        return ''
    return text.splitlines()[-1] if text else 'adb failed (%d)' % p.returncode


def push(serial: str, local, remote: str, cancel: threading.Event, tick=None) -> str:
    """Put the local file at the phone's path (its folder must exist). '' when it worked, else why not."""
    return _transfer(serial, ['push', str(local), remote], cancel, tick)


def pull(serial: str, remote: str, local, cancel: threading.Event, tick=None) -> str:
    return _transfer(serial, ['pull', remote, str(local)], cancel, tick)


def disconnect(serial: str) -> bool:
    """Drop a Wi-Fi connection ('192.168.1.5:5555'). A phone on a cable cannot be dropped from here."""
    if not re.fullmatch(r'[\w.\-]+:\d+', serial):
        return False
    return idevice._run([exe(), 'disconnect', serial], 8)[0] == 0
