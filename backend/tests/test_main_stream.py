import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from fastapi import Request

import main


def _event_payload(raw: str) -> dict:
    data_line = next(line for line in raw.splitlines() if line.startswith("data:"))
    return json.loads(data_line.removeprefix("data:").strip())


class MainStreamTests(unittest.TestCase):
    def test_agent_traces_include_active_temporal_shadow(self):
        active = {"id": "run-1"}
        with patch.object(main, "_require_owned"), patch.object(
            main.temporal_service, "enabled", return_value=True
        ), patch.object(
            main.run_store, "active_run_summary", AsyncMock(return_value=active)
        ), patch.object(main.game, "get_agent_traces", return_value=[]) as get_traces:
            result = asyncio.run(main.agent_traces("save-1", user_id="default"))

        self.assertEqual(result, {"traces": [], "cursor": 0})
        self.assertEqual(
            get_traces.call_args.kwargs["additional_session_ids"],
            ("shadow:run-1",),
        )

    def test_director_reads_active_temporal_shadow(self):
        active = {"id": "run-1"}
        with patch.object(main, "_require_owned"), patch.object(
            main.temporal_service, "enabled", return_value=True
        ), patch.object(
            main.run_store, "active_run_summary", AsyncMock(return_value=active)
        ), patch.object(main.store, "exists", return_value=True), patch.object(
            main.game, "reload_persisted_state"
        ) as reload_state, patch.object(
            main.game, "get_director_state", return_value={"event": {"summary": "冲突"}}
        ) as get_state, patch.object(main.game, "get_turns", return_value=2):
            result = asyncio.run(main.director("save-1", user_id="default"))

        self.assertEqual(result["director_state"]["event"]["summary"], "冲突")
        reload_state.assert_called_once_with("shadow:run-1")
        get_state.assert_called_once_with("shadow:run-1")

    def test_director_refreshes_canonical_save_after_temporal_commit(self):
        with patch.object(main, "_require_owned"), patch.object(
            main.temporal_service, "enabled", return_value=True
        ), patch.object(
            main.run_store, "active_run_summary", AsyncMock(return_value=None)
        ), patch.object(
            main.game, "reload_persisted_state"
        ) as reload_state, patch.object(
            main.game, "get_director_state", return_value={"event": {"title": "新事件"}}
        ), patch.object(main.game, "get_turns", return_value=19):
            result = asyncio.run(main.director("save-1", user_id="default"))

        reload_state.assert_called_once_with("save-1")
        self.assertEqual(result["director_state"]["event"]["title"], "新事件")
        self.assertEqual(result["turns"], 19)

    def test_load_refreshes_canonical_save_after_temporal_commit(self):
        persisted = {"turns": 19, "version": 19}
        with patch.object(main, "_require_owned"), patch.object(
            main.temporal_service, "enabled", return_value=True
        ), patch.object(
            main.run_store, "active_run_summary", AsyncMock(return_value=None)
        ), patch.object(
            main.game, "reload_persisted_state"
        ) as reload_state, patch.object(
            main.game, "get_transcript", return_value=[{"role": "narration", "text": "新正文"}]
        ), patch.object(
            main.game, "get_story_card_info", return_value={}
        ), patch.object(
            main.game, "get_character_state", return_value={}
        ), patch.object(
            main.game, "get_world_memory", return_value=[]
        ), patch.object(
            main.game, "get_inventory", return_value=[]
        ), patch.object(
            main.game, "get_director_state", return_value={"event": {"title": "新事件"}}
        ), patch.object(
            main.game, "get_world_state", return_value={}
        ), patch.object(main.store, "load", return_value=persisted):
            result = asyncio.run(main.load("save-1", Request({"type": "http"}), user_id="default"))

        reload_state.assert_called_once_with("save-1")
        self.assertEqual(result["transcript"][-1]["text"], "新正文")
        self.assertEqual(result["director_state"]["event"]["title"], "新事件")
        self.assertEqual((result["turns"], result["version"]), (19, 19))

    def test_manual_state_reconcile_refreshes_temporal_save_first(self):
        latest = "第 21 回合最新正文"
        result = {"character_state": {"realm": "炼气一层"}, "updates": {}}
        with patch.object(main.game, "owned_by", return_value=True), patch.object(
            main.temporal_service, "enabled", return_value=True
        ), patch.object(
            main.run_store, "active_run_summary", AsyncMock(return_value=None)
        ), patch.object(
            main.game, "reload_persisted_state"
        ) as reload_state, patch.object(
            main.game, "get_transcript",
            return_value=[{"role": "narration", "text": latest}],
        ), patch.object(
            main.game, "reconcile_character_state_from_text",
            AsyncMock(return_value=result),
        ) as reconcile:
            actual = asyncio.run(main.reconcile_character_state(
                main.SidBody(sid="save-1"), user_id="default"
            ))

        reload_state.assert_called_once_with("save-1")
        reconcile.assert_awaited_once_with("save-1", latest)
        self.assertEqual(actual, result)

    def test_manual_state_reconcile_rejects_active_temporal_turn(self):
        with patch.object(main.game, "owned_by", return_value=True), patch.object(
            main.temporal_service, "enabled", return_value=True
        ), patch.object(
            main.run_store, "active_run_summary",
            AsyncMock(return_value={"id": "run-1", "status": "running"}),
        ), patch.object(
            main.game, "reload_persisted_state"
        ) as reload_state:
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(main.reconcile_character_state(
                    main.SidBody(sid="save-1"), user_id="default"
                ))

        self.assertEqual(raised.exception.status_code, 409)
        reload_state.assert_not_called()

    def test_empty_model_output_is_not_committed(self):
        committed = []
        rolled_back = []

        async def empty_stream(*args, **kwargs):
            if False:
                yield ""

        async def collect():
            return [event async for event in main._stream(
                [], committed.append, request_type="opening", session_id="sid",
                on_error=lambda: rolled_back.append(True),
            )]

        with patch.object(main, "stream_chat", empty_stream):
            events = asyncio.run(collect())

        self.assertEqual(committed, [])
        self.assertEqual(rolled_back, [True])
        self.assertEqual(len(events), 1)
        self.assertIn("未保存", _event_payload(events[0])["message"])

    def test_nonempty_model_output_is_committed(self):
        committed = []

        async def text_stream(*args, **kwargs):
            yield "正文"

        async def collect():
            return [event async for event in main._stream(
                [], committed.append, request_type="opening", session_id="sid",
            )]

        with patch.object(main, "stream_chat", text_stream):
            events = asyncio.run(collect())

        self.assertEqual(committed, ["正文"])
        self.assertTrue(any(event.startswith("event: done") for event in events))

    def test_inquiry_react_answer_is_streamed_and_committed(self):
        committed = []

        async def fake_inquiry(*args, **kwargs):
            return "据你所知，这是旧事。", [{"tool": "search_memory"}]

        async def collect():
            return [event async for event in main._answer_inquiry("sid", "这是何物？")]

        with patch.object(main.game, "run_inquiry_react", fake_inquiry), patch.object(
            main.game, "commit_inquiry_memory",
            side_effect=lambda sid, question, answer: committed.append((sid, question, answer)),
        ):
            events = asyncio.run(collect())

        self.assertEqual(committed, [("sid", "这是何物？", "据你所知，这是旧事。")])
        self.assertEqual(_event_payload(events[0])["text"], "据你所知，这是旧事。")
        self.assertTrue(events[-1].startswith("event: done"))


if __name__ == "__main__":
    unittest.main()
