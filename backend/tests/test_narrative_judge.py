import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

import game
import main
import narrative_judge
import run_store
import store


class NarrativeJudgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_next_action_commits_while_judge_is_running(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "saves.db"
            env = {"DATABASE_URL": f"sqlite+aiosqlite:///{path}", "TEMPORAL_ENABLED": "0"}
            entered_judge = asyncio.Event()
            release_judge = asyncio.Event()

            async def complete(messages, **kwargs):
                request = json.loads(messages[1]["content"])
                if kwargs["turn"] == 2:
                    self.assertEqual(len(request["history"]), 1)
                    self.assertEqual(request["target"]["action"], "检查玉佩")
                    entered_judge.set()
                    await release_judge.wait()
                    return json.dumps({
                        "has_conflict": True,
                        "conflicts": [{
                            "type": "物品",
                            "historical_turn": 1,
                            "historical_evidence": "玉佩已经摔碎",
                            "current_evidence": "玉佩仍是完整的",
                            "reason": "同一枚玉佩的状态互斥",
                        }],
                    })
                return '{"has_conflict":false,"conflicts":[]}'

            async def stream(_messages, **kwargs):
                yield {1: "玉佩已经摔碎。", 2: "玉佩仍是完整的。", 3: "你离开了石屋。"}[kwargs["turn"]]

            async def no_postprocess(*_args, **_kwargs):
                return None

            with (
                patch.dict(os.environ, env),
                patch.object(store, "DATA_DIR", directory),
                patch.object(store, "DB_PATH", str(path)),
                patch.object(main, "stream_chat", stream),
                patch.object(game, "prepare_opening", no_postprocess),
                patch.object(game, "prepare_action", no_postprocess),
                patch.object(game, "reconcile_character_state_from_text", no_postprocess),
                patch.object(game, "reconcile_location_state", no_postprocess),
                patch.object(game, "_schedule_memory_extraction"),
                patch.object(game, "_schedule_director_audit"),
                patch.object(game, "_schedule_narrative_observer"),
                patch.object(narrative_judge.llm, "complete_chat", complete),
                patch.object(narrative_judge, "POLL_SECONDS", 0.01),
            ):
                await run_store.close()
                await main._startup()
                sid = game.create_session(user_id="owner")
                try:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=main.app),
                        base_url="http://test",
                        headers={"X-User-ID": "owner"},
                    ) as client:
                        async def generate(action=None):
                            if action is None:
                                response = await client.get("/api/opening", params={"sid": sid})
                            else:
                                response = await client.post("/api/action", json={"sid": sid, "text": action})
                            self.assertEqual(response.status_code, 200)
                            self.assertIn("event: done", response.text)

                        await generate()
                        await generate("检查玉佩")
                        await asyncio.wait_for(entered_judge.wait(), timeout=3)
                        await asyncio.wait_for(generate("离开石屋"), timeout=3)
                        response = await client.get("/api/narrative-judgments", params={"sid": sid})
                        self.assertEqual([row["status"] for row in response.json()["judgments"]],
                                         ["pending", "pending", "no_history"])
                        release_judge.set()
                        async with asyncio.timeout(3):
                            while True:
                                response = await client.get("/api/narrative-judgments", params={"sid": sid})
                                rows = response.json()["judgments"]
                                if rows[0]["status"] == "completed":
                                    break
                                await asyncio.sleep(0.01)
                        self.assertFalse(rows[0]["has_conflict"])
                        self.assertEqual(rows[1]["conflicts"][0]["historical_turn"], 1)
                        response = await client.get("/api/narrative-judgments", params={"sid": sid},
                                                    headers={"X-User-ID": "someone-else"})
                        self.assertEqual(response.status_code, 404)
                finally:
                    release_judge.set()
                    await main._shutdown()
                    game._CACHE.pop(sid, None)
