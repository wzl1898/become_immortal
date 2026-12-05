"""AgeMem policy and shared story context for one save."""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import time
import uuid

import embed
import store
from llm import complete_chat, config_from_env

LOG = logging.getLogger(__name__)
MAX_STEPS = 8
MAX_CONTEXT_CHARS = int(os.getenv("AGEMEM_CONTEXT_CHARS", "6000"))
CONFIG = config_from_env("MEMORY_LLM")


def enabled(state):
    return state.get("memory_mode") == "agemem"


def render(items, before_turn=None):
    labels = {"player_action": "玩家", "narration": "正文", "summary": "摘要"}
    return "\n\n".join(
        f"第{item['start_turn']}–{item['end_turn']}回合（{labels[item['kind']]}）\n{item['text']}"
        for item in items if before_turn is None or item["end_turn"] < before_turn
    )


def append_turn(state, action, narration, turn):
    for kind, text in (("player_action", action), ("narration", narration)):
        if text:
            state["stm"].append({"id": f"turn-{turn}-{kind}", "kind": kind,
                                 "start_turn": turn, "end_turn": turn, "text": text})


def _text(item):
    return str(item.get("text") or "")


def _terms(text):
    return set(re.findall(r"[a-z0-9]+|[\u3400-\u9fff]", text.lower()))


def _rank(sid, items, query, limit, *, persisted):
    if not items:
        return []
    ids = store.agemem_rank(sid, query, limit) if persisted else []
    by_id = {item["id"]: item for item in items}
    if ids:
        return [by_id[mid] for mid in ids if mid in by_id]
    candidates = [_text(item) for item in items]
    matches = embed.recall(query, candidates, top_k=limit, threshold=0.25)
    if matches:
        return [items[index] for index in matches]
    terms = _terms(query)
    scored = [(len(terms & _terms(text)), index) for index, text in enumerate(candidates)]
    return [items[index] for score, index in sorted(scored, reverse=True)[:limit] if score]


def _required(args, key):
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} 必须是非空文本")
    return value.strip()


class Workspace:
    def __init__(self, state, phase):
        self.sid = state["session_id"]
        self.turn = state["turns"]
        self.phase = phase
        self.items = copy.deepcopy(state.get("world_memory", []))
        self.stm = copy.deepcopy(state.get("stm", []))
        self.entities = copy.deepcopy(state.get("world_entities", {}))
        self.retrieved = {}
        self.operations = []
        self.changed = False

    def execute(self, name, args):
        if name == "retrieve_memory":
            query = _required(args, "query")
            limit = max(1, min(8, int(args.get("top_k", 3))))
            rows = _rank(self.sid, self.items, query, limit, persisted=not self.changed)
            self.retrieved.update((item["id"], item) for item in rows)
            return {"results": rows}
        if self.phase != "maintain":
            raise ValueError("检索阶段仅开放 retrieve_memory")
        if name in {"add_memory", "update_memory", "delete_memory"}:
            return self.mutate_memory(name, args)
        if name == "summary_context":
            positions = {item["id"]: i for i, item in enumerate(self.stm)}
            first = positions.get(_required(args, "first_id"))
            last = positions.get(_required(args, "last_id"))
            if first is None or last is None or first > last:
                raise ValueError("摘要区间无效")
            segment = self.stm[first:last + 1]
            summary = _required(args, "summary")
            if any(item["end_turn"] >= self.turn for item in segment):
                raise ValueError("本轮原始行动和正文必须保留")
            if len(summary) >= sum(len(item["text"]) for item in segment):
                raise ValueError("摘要必须缩短原始文本")
            record = {"id": uuid.uuid4().hex, "kind": "summary", "start_turn": segment[0]["start_turn"],
                      "end_turn": segment[-1]["end_turn"], "text": summary}
            self.stm[first:last + 1] = [record]
            return {"summary_id": record["id"]}
        if name == "filter_context":
            ids = args.get("context_ids")
            if not isinstance(ids, list) or not ids or not all(isinstance(key, str) for key in ids):
                raise ValueError("context_ids 必须是记录 ID 数组")
            allowed = {item["id"] for item in self.stm if item["end_turn"] < self.turn}
            if not set(ids) <= allowed:
                raise ValueError("只能过滤当前 STM 中的历史记录")
            self.stm = [item for item in self.stm if item["id"] not in ids]
            return {"removed_context_ids": ids}
        raise ValueError("未知记忆工具")

    def mutate_memory(self, name, args):
        if name == "add_memory":
            content = _required(args, "content")
            existing = next((item for item in self.items if _text(item) == content), None)
            if existing:
                return {"memory_id": existing["id"], "already_present": True}
            scope = args.get("scope", "event")
            kind = args.get("type", "plot")
            if scope not in {"state", "event"} or kind not in {"plot", "character", "item", "location"}:
                raise ValueError("无效的记忆 scope/type")
            item = {"id": uuid.uuid4().hex, "text": content, "scope": scope, "type": kind,
                    "turn": self.turn, "ts": time.time(), "source": "agemem", "importance": 0.5,
                    "entities": [str(e) for e in args.get("entities", [])] if isinstance(args.get("entities"), list) else []}
            if scope == "state":
                subject = _required(args, "subject")
                cid = args.get("canonical_id")
                if cid and cid not in self.entities:
                    raise ValueError("canonical_id 不存在")
                if not cid:
                    cid = next((key for key, entity in self.entities.items() if entity.get("name") == subject), None)
                if not cid:
                    cid = f"ent_{uuid.uuid4().hex[:12]}"
                    self.entities[cid] = {"name": subject, "aliases": [], "identity": content}
                if any(m.get("scope") == "state" and m.get("type") == kind and m.get("canonical_id") == cid for m in self.items):
                    raise ValueError("该实体已有状态，请检索并调用 update_memory")
                item.update(subject=subject, canonical_id=cid)
            self.items.append(item)
            self.changed = True
            return {"memory_id": item["id"]}
        mid = _required(args, "memory_id")
        if mid not in self.retrieved:
            raise ValueError("先检索目标记忆以获得 ID")
        item = next((row for row in self.items if row["id"] == mid), None)
        if item is None:
            raise ValueError("记忆不存在")
        if name == "delete_memory":
            if args.get("confirmation") is not True:
                raise ValueError("删除需要 confirmation=true")
            self.items.remove(item)
        else:
            item["text"] = _required(args, "content")
            item["ts"] = time.time()
            if item.get("type") == "qa":
                item.pop("q", None)
                item.pop("a", None)
                item["type"] = "plot"
            if item.get("scope") == "state":
                item["turn"] = self.turn
        self.retrieved.pop(mid, None)
        self.changed = True
        return {"memory_id": mid}

    def compact_if_needed(self):
        # Bounded fallback when the model fails to manage its context budget.
        removed = []
        while len(render(self.stm)) > MAX_CONTEXT_CHARS:
            older = next((item for item in self.stm if item["end_turn"] < self.turn), None)
            if older is None:
                break
            self.stm.remove(older)
            removed.append(older["id"])
        if removed:
            self.operations.append({"tool": "budget_filter", "result": {"removed_context_ids": removed}})


SYSTEM = """你是文字冒险的记忆 Agent。只能管理已实际发生的剧情信息，尊重玩家行动和当前世界状态。工具调用输出严格 JSON 对象 {"tool":"工具名","arguments":{...}}，每次一个；工具结果会反馈给你。结束时输出 {"done":true}。不得编造事实或将计划、传闻当作确认的事实。
工具 retrieve_memory(query, top_k=3) 检索长期记忆并给出 ID 和内容。信息不足时按需检索，可多次使用不同查询。
"""
MAINTAIN = """当前是回合后处理。只保存可复用的具体事实、重大事件、人物关系、物件、地点、伏笔。state 是会变化的实体当前状态，event 是已经发生的历史，须注明实际发生回合。已知内容复述不重复新增。工具返回 error 时修正参数，成功后继续处理其他事实或结束，禁止重复同一操作。更新或删除前必须检索出目标 ID。工具 add_memory(content, scope, type, subject, canonical_id, entities) 新增。scope 必须为 state 或 event；type 必须为 plot、character、item 或 location。canonical_id 只用于已有的 state 实体，否则省略。例：{"tool":"add_memory","arguments":{"content":"第12回合，玩家与张三约好次日在门口会面。","scope":"event","type":"plot"}}。update_memory(memory_id, content) 更新；delete_memory(memory_id, confirmation=true) 删除明确错误或失效的记录。已发生事件应保留。取舍依据为本轮实际行动和正文。工具 summary_context(first_id, last_id, summary) 压缩历史连续区间，保留具体已确认事实与未解决事项；filter_context(context_ids) 移除无关或重复的历史记录。当前回合记录必须保留；请主动将 STM 压缩至预算内。"""


async def run(state, task, phase):
    workspace = Workspace(state, phase)
    system = SYSTEM + (MAINTAIN if phase == "maintain" else "当前是统一检索阶段。仅使用 retrieve_memory。根据当前任务和 STM 判断是否需要长期记忆；足够时只输出结束 JSON。你不负责回答任务，禁止输出自然语言回答。")
    exchange = []
    for _ in range(MAX_STEPS):
        payload = {"task": task, "turn": workspace.turn, "stm": workspace.stm,
                   "context_budget_chars": MAX_CONTEXT_CHARS, "retrieved": list(workspace.retrieved.values())}
        if phase == "maintain":
            payload["known_entities"] = workspace.entities
            payload["completed_operations"] = [
                {"tool": event["tool"], "result": {key: value for key, value in event["result"].items() if key != "results"}}
                for event in workspace.operations
            ]
        messages = [{"role": "system", "content": system}, {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}, *exchange]
        try:
            raw = await complete_chat(messages, config=CONFIG, temperature=0.1, max_tokens=900,
                                      request_type=f"memory_{phase}", session_id=workspace.sid,
                                      turn=workspace.turn + (1 if phase == "retrieve" else 0))
            result = json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
            if not isinstance(result, dict):
                raise ValueError("预期 JSON 对象")
            if result.get("done") is True:
                break
            name, args = result.get("tool"), result.get("arguments")
            if not isinstance(args, dict):
                raise ValueError("无效工具参数")
            try:
                output = await asyncio.to_thread(workspace.execute, name, args)
            except (ValueError, TypeError) as exc:
                output = {"error": str(exc)}
            event = {"tool": name, "arguments": args, "result": output}
            workspace.operations.append(event)
            # Rebuild active context after each operation; do not replay removed content.
            exchange = [{"role": "assistant", "content": json.dumps(result, ensure_ascii=False)},
                        {"role": "user", "content": json.dumps({"tool_result": {k: v for k, v in output.items() if k != "results"}}, ensure_ascii=False)}]
        except (ValueError, TypeError) as exc:
            workspace.operations.append({"tool": "invalid_response", "result": {"error": str(exc)}})
            exchange = [{"role": "user", "content": "上一步输出格式错误。若已完成，输出结束 JSON；否则输出合法工具调用。"}]
            continue
        except Exception as exc:
            LOG.exception("AgeMem %s failed for %s", phase, workspace.sid)
            workspace.operations.append({"tool": "error", "result": {"error": str(exc)}})
            break
    return workspace


async def retrieve(state, task, *, persist=True):
    workspace = await run(state, task, "retrieve")
    selected = list(workspace.retrieved.values())[:12]
    if persist:
        if not await asyncio.to_thread(store.save_agemem, workspace.sid, selection=selected, operations=workspace.operations, expected_turn=workspace.turn):
            raise RuntimeError("记忆检索期间存档发生变化")
        state["memory_selection"] = selected
    else:
        await asyncio.to_thread(store.save_agemem, workspace.sid, operations=workspace.operations, expected_turn=workspace.turn)
    return selected


async def maintain(state, task):
    workspace = await run(state, task, "maintain")
    workspace.compact_if_needed()
    if await asyncio.to_thread(store.save_agemem, workspace.sid, items=workspace.items if workspace.changed else None, stm=workspace.stm,
                               entities=workspace.entities, operations=workspace.operations, expected_turn=workspace.turn):
        state.update(stm=workspace.stm, world_memory=workspace.items, world_entities=workspace.entities)
