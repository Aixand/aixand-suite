"""Check a durable session using the Python SDK shipped by Suite alpha.7."""
import asyncio
from importlib.metadata import version
import json
from pathlib import Path
import sys

from undercurrent import Client


async def exercise_terminal(client, name):
    marker = b"terminal output for the Undercurrent upgrade"
    command = f"import sys; print({marker.decode()!r}, flush=True); sys.stdin.readline()"
    session = await client.start([sys.executable, "-I", "-B", "-u", "-c", command], name=name)
    try:
        async with asyncio.timeout(15):
            while marker not in (await client.read_output(session)).data:
                await asyncio.sleep(0.05)
    finally:
        await client.stop(session, force=True)
    return session.id


async def qualify(phase, home, bridge, workspace):
    assert version("aixand-undercurrent-sdk") == "0.1.0b0"
    state = Path(workspace) / "undercurrent-qualification.json"
    async with Client(home=home, bridge=bridge, request_timeout=20) as client:
        if phase == "before":
            name = "undercurrent-before-upgrade"
            expected = {await exercise_terminal(client, name): name}
        else:
            expected = json.loads(state.read_text(encoding="utf-8"))
            if phase == "after":
                name = "undercurrent-after-upgrade"
                expected[await exercise_terminal(client, name)] = name

        sessions = {row.id: row.name for row in await client.list() if row.id in expected}
        assert sessions == expected
        state.write_text(json.dumps(expected), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(qualify(*sys.argv[1:]))
