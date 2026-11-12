"""Let phones on the home network reach the sync port through this computer's firewall, with the system's own password prompt.

Opening a port always needs admin rights, so this asks for them the way the desktop does (polkit on Linux, the UAC prompt on
Windows) instead of sending the person to a terminal. Only the home-network ranges are opened, never the whole internet.
"""
from __future__ import annotations

import shutil
import subprocess
import sys

NETS = ('192.168.0.0/16', '10.0.0.0/8', '172.16.0.0/12')
RULE = 'AudioCrate phone sync'


def _out(*cmd: str) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ''


def plan(port: int):
    """(firewall name, command to run as admin) for the firewall that is on, or None when nothing here needs opening."""
    if sys.platform == 'win32':
        rules = ' & '.join('netsh advfirewall firewall add rule name="%s" dir=in action=allow protocol=%s localport=%d '
                           'profile=private remoteip=localsubnet' % (RULE, p, port) for p in ('TCP', 'UDP'))
        return 'Windows Firewall', ['cmd.exe', '/c', rules]
    if not sys.platform.startswith('linux'):
        return None
    if shutil.which('ufw') and _out('systemctl', 'is-active', 'ufw') == 'active':
        return 'ufw', ['ufw-allow'] + ['ufw allow from %s to any port %d' % (n, port) for n in NETS]
    if shutil.which('firewall-cmd') and _out('firewall-cmd', '--state') == 'running':
        zone = _out('firewall-cmd', '--get-default-zone') or 'public'
        rules = ['firewall-cmd --permanent --zone=%s --add-rich-rule=\'rule family=ipv4 source address=%s port port=%d '
                 'protocol=%s accept\'' % (zone, n, port, p) for n in NETS for p in ('tcp', 'udp')]
        return 'firewalld', ['firewalld-allow'] + rules + ['firewall-cmd --reload']
    return None


def allow(port: int) -> tuple[bool, str]:
    """Run the plan with an admin prompt. Blocks until the person has answered it, so call it off the main thread."""
    p = plan(port)
    if p is None:
        return False, 'No firewall that needs opening was found.'
    name, cmd = p
    try:
        if sys.platform == 'win32':
            import ctypes
            ok = ctypes.windll.shell32.ShellExecuteW(None, 'runas', cmd[0], ' '.join(cmd[1:]), None, 0) > 32
            return ok, 'Allowed in %s.' % name if ok else 'The prompt was declined.'
        if not shutil.which('pkexec'):
            return False, 'pkexec is not installed. Run this as an administrator: ' + ' ; '.join(cmd[1:])
        r = subprocess.run(['pkexec', 'sh', '-c', ' && '.join(cmd[1:])], capture_output=True, text=True, timeout=300)
        if r.returncode == 0:
            return True, 'Allowed in %s.' % name
        return False, 'The prompt was declined.' if r.returncode in (126, 127) else (r.stderr.strip() or 'It did not work.')
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
