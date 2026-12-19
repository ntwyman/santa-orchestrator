import os
from pathlib import Path
import tempfile
import unittest
import asyncio

from deployment.init_env import initialize

class DeploymentPasswordTests(unittest.TestCase):
    def test_secret_created_private_and_never_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/".env"
            initialize(path)
            before = path.read_text()
            self.assertRegex(before, r"^SANTA_DB_PASSWORD=[0-9a-f]{64}\n$")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                initialize(path)
            self.assertEqual(path.read_text(), before)

ENABLED = os.environ.get("TEMPORAL_INTEGRATION") == "1"
@unittest.skipUnless(ENABLED, "opt-in deployment smoke workflow")
class DeploymentSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_restart_before_review(self):
        from temporalio.testing import WorkflowEnvironment
        from deployment.pilot import serve, prepare, finish
        options={}
        if os.environ.get("TEMPORAL_TEST_SERVER_DIR"):
            path = os.environ["TEMPORAL_TEST_SERVER_DIR"]
            os.makedirs(path,exist_ok=True)
            options["download_dest_dir"]=path
        async with await WorkflowEnvironment.start_time_skipping(**options) as env:
            with tempfile.TemporaryDirectory() as d:
                async def stop(task):
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                root=Path(d)
                worker=asyncio.create_task(serve(env.client,root))
                try:
                    workflow_id=await prepare(env.client)
                finally:
                    await stop(worker)
                worker=asyncio.create_task(serve(env.client,root))
                try:
                    result=await finish(env.client,workflow_id)
                    self.assertEqual(result["state"],"accepted")
                    self.assertEqual(len(list(root.iterdir())),1)
                finally:
                    await stop(worker)
