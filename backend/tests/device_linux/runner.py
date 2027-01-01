"""run() in a process of its own, so that a test can kill it, freeze it or weigh it.

stdin: {"target": {...}, "pem": "...", "runs": [[script, limit], ...], "freeze": bool}
stdout: one JSON line per run: how it ended and the peak memory so far, in bytes.
"""
import asyncio
import dataclasses
import json
import os
import resource
import signal
import sys
import uuid

from app.services import device_exec, runtime_manager
from tests.device_linux import shell


async def main(job: dict) -> None:
    async def key(_credential_id):
        return job["pem"]

    runtime_manager._load_vault_ssh_private_key = key
    device_exec.register("linux", shell())
    target = device_exec.Target(credential_id=uuid.uuid4(), **job["target"])

    async def started(_pid, _pid_started):
        if job.get("freeze"):  # right after the script went out
            asyncio.get_running_loop().call_soon(os.kill, os.getpid(), signal.SIGSTOP)
        return True

    for script, limit in job["runs"]:
        ended = await device_exec.run(target, script, limit, started=started, stop=asyncio.Event())
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
        print(json.dumps({**dataclasses.asdict(ended), "peak": peak}), flush=True)


asyncio.run(main(json.load(sys.stdin)))
