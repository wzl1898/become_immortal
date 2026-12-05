import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import agemem
import game
import store


class AgeMemTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.old_paths = store.DATA_DIR, store.DB_PATH
        store.DATA_DIR = self.directory.name
        store.DB_PATH = os.path.join(self.directory.name, "saves.db")
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.restore_paths)
        self.embedding = patch("agemem.embed.embed", return_value=[])
        self.embedding.start()
        self.addCleanup(self.embedding.stop)
        store.init()
        self.sid = game.create_session(memory_mode="agemem")
        self.addCleanup(game._CACHE.pop, self.sid, None)
        self.state = game._get(self.sid)
        self.state["turns"] = 3
        agemem.append_turn(self.state, "询问", "青竹七是暗号。", 1)
        agemem.append_turn(self.state, "看天气", "天空晴朗。", 2)
        agemem.append_turn(self.state, "等待", "卖家尚未出现。", 3)
        store.save_state(self.sid, self.state["messages"], [], 3, stm=self.state["stm"])

    def restore_paths(self):
        store.DATA_DIR, store.DB_PATH = self.old_paths

    async def test_tools_and_persisted_shared_context(self):
        workspace = agemem.Workspace(self.state, "maintain")
        added = workspace.execute("add_memory", {"content": "青竹七是暗号", "scope": "event", "type": "plot"})
        mid = added["memory_id"]
        self.assertEqual(workspace.execute("retrieve_memory", {"query": "青竹七"})["results"][0]["id"], mid)
        workspace.execute("update_memory", {"memory_id": mid, "content": "暗号已改为青竹八"})
        workspace.execute("summary_context", {"first_id": "turn-1-player_action",
                                             "last_id": "turn-1-narration", "summary": "暗号青竹七"})
        workspace.execute("filter_context", {"context_ids": ["turn-2-player_action", "turn-2-narration"]})
        with self.assertRaises(ValueError):
            workspace.execute("filter_context", {"context_ids": ["turn-3-narration"]})
        store.save_agemem(self.sid, items=workspace.items, stm=workspace.stm)
        state = game.reload_persisted_state(self.sid)
        context = game._story_context(state)
        self.assertIn("暗号青竹七", context)
        self.assertIn("卖家尚未出现", context)
        self.assertNotIn("天空晴朗", context)
        self.assertIn(context, game._narrative_context_messages(state)[1]["content"])
        self.assertIn(context, game._director_pacing_messages(state, "继续等待", {})[1]["content"])
        self.assertEqual(state["world_memory"][0]["text"], "暗号已改为青竹八")
        workspace = agemem.Workspace(state, "maintain")
        workspace.execute("retrieve_memory", {"query": "青竹八"})
        workspace.execute("delete_memory", {"memory_id": mid, "confirmation": True})
        store.save_agemem(self.sid, items=workspace.items)
        self.assertEqual(store.load(self.sid)["world_memory"], [])

    async def test_agent_loop_and_mode_isolation(self):
        replies = [
            '{"tool":"add_memory","arguments":{"content":"卖家暗号青竹七","scope":"event","type":"plot"}}',
            '{"done":true}',
            '{"tool":"retrieve_memory","arguments":{"query":"卖家暗号"}}',
            '{"done":true}',
        ]
        with patch.object(agemem, "complete_chat", AsyncMock(side_effect=replies)):
            await agemem.maintain(self.state, "维护本轮")
            rows = await agemem.retrieve(self.state, "卖家暗号")
        self.assertEqual(len(rows), 1)
        self.assertEqual(store.load(self.sid)["memory_selection"], rows)
        rag = store.create("RAG", [{"role": "system", "content": "rules"}])
        self.assertEqual(store.load(rag)["memory_mode"], "rag")
        self.assertEqual(store.load(rag)["world_memory"], [])
        shadow = "shadow:agemem-test"
        store.clone_for_run(self.sid, shadow)
        snapshot = {"save": store.load(shadow)}
        store.save_agemem(shadow, items=[], stm=[])
        self.assertEqual(len(store.load(self.sid)["world_memory"]), 1)
        store.restore_run_clone(shadow, snapshot)
        self.assertEqual(store.load(shadow)["world_memory"], rows)
        store.delete_run_clone(shadow)
