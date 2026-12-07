"""Start editable Carrier and record the CLI module in the running process."""
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from carrier import cli

receipt = Path(sys.argv.pop(1))
with NamedTemporaryFile(mode='w', encoding='utf-8', dir=receipt.parent, delete=False) as stream:
    pending = Path(stream.name)
    json.dump({'pid': os.getpid(), 'python': sys.executable,
               'module': str(Path(cli.__file__).resolve())}, stream)
try:
    pending.replace(receipt)
finally:
    pending.unlink(missing_ok=True)
cli.main()
