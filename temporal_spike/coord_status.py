"""Read-only status of the ORCH-007 pilot Coordinator: prints the board query as JSON."""
import asyncio
import json
import sys

from temporalio.client import Client

from .coord_policy import WORKFLOW_ID


async def main(address="127.0.0.1:7233"):
    client = await Client.connect(address)
    board = await client.get_workflow_handle(WORKFLOW_ID).query("board")
    json.dump(board, sys.stdout, indent=2, sort_keys=True)
    print()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:2]))
