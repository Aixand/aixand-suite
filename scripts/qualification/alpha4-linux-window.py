"""Check the installed native window inside a disposable X server."""

import os
import signal
import subprocess
import sys
import time


binary, role = sys.argv[1:]
env = {**os.environ, 'GDK_BACKEND': 'x11', 'LIBGL_ALWAYS_SOFTWARE': '1',
       'WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS': '1', 'WEBKIT_DISABLE_COMPOSITING_MODE': '1'}
process = subprocess.Popen([binary], env=env, start_new_session=True)
try:
    time.sleep(12)
    assert process.poll() is None, 'Application exited before the launch check'
    tree = subprocess.check_output(['xwininfo', '-root', '-tree'], env=env, text=True)
    assert 'Aixand' in tree, 'Native window was not created'
    if role == 'client':
        listeners = subprocess.run(['lsof', '-nP', '-a', '-p', str(process.pid), '-iTCP', '-sTCP:LISTEN'],
                                   capture_output=True, text=True)
        assert listeners.returncode == 1 and not listeners.stdout.strip()
finally:
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
