"""游戏会话状态管理（持久化版）。

内存里缓存活跃存档，SQLite 落盘。每手结束 write-through 写库，
重启后可从库里读档继续。

每个存档维护三份核心数据：
- messages   : 喂给 LLM 的消息（system + user/assistant，按 MAX_TURNS 截断）
- transcript : 展示用剧情块列表 [{role: narration|player, text}]，只增不删
- character_state : 主角当前状态快照，由故事卡初始化、状态校准 Agent增量更新
- world_memory : 长期世界记忆，独立于短期上下文窗口，按需召回注入
"""

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import time
import uuid
from dataclasses import replace

import constraints
import agemem
import embed
import store
import story_cards
import background
from llm import complete_chat, config_from_env
from prompts import OPENING_PROMPT, render_prompt, render_system_prompt

# save_id -> {"messages": list[dict], "transcript": list[dict], "turns": int, "character_state": dict, "world_memory": list[dict]}
_CACHE: dict[str, dict] = {}
_LOG = logging.getLogger(__name__)

# 保留的历史轮数（system 之外），防止上下文无限增长
MAX_TURNS = 40
RECENT_RAW_ROUNDS = 16
NARRATIVE_RECENT_RAW_ROUNDS = 2
SUMMARY_INTERVAL = 10
STAGE_SUMMARY_MAX_CHARS = 1800

# 世界记忆注入后续生成时的规模上限。
WORLD_MEMORY_RECALL_TOP_K = 8
WORLD_MEMORY_RECALL_THRESHOLD = 0.32
WORLD_MEMORY_INJECT_MAX_CHARS = 2200
MEMORY_EXTRACT_MAX_ITEMS = 5
VIEWPOINT_UPDATE_LIMIT = 8
# 提取前召回多少条已有记忆喂给提取器判增量（避免复述型重复入库）
MEMORY_EXTRACT_RECALL_K = 8
NARRATIVE_OBSERVER_NO_CONFLICT_LIMIT = 3
NARRATIVE_OBSERVER_MAX_TOKENS = int(os.getenv("NARRATIVE_OBSERVER_MAX_TOKENS", "320"))

# 喂给问询的"当前情境"取最近多少条 narration 的正文
INQUIRY_SCENE_TURNS = 3

# ---- 物品冷热分离 ----
# 热窗口：物品最后一次在剧情正文里被提及后，往后多少回合内算"热"（每回合注入）。
# 连续 HOT_TURNS 回合正文都没提到 → 变冷、进折叠区、退出注入。
HOT_TURNS = 5
# 冷物品语义召回：命中数上限与相似度阈值（阈值实测微调）。
RECALL_TOP_K = 3
RECALL_THRESHOLD = 0.35

DEFAULT_NAME = story_cards.get()["default_save_name"]

# ---- 导演模块（实时事件骨架）----
# 同一语义意图第二次必须结算。
DIRECTOR_INTENT_MAX_ATTEMPTS = 2
# 同一场景黏多少轮就要求导演切换节拍或场景。
DIRECTOR_SCENE_STALE_TURNS = 3
DIRECTOR_PLAN_MAX_CHARS = 1800
DIRECTOR_EVENT_ACTIONS = {"start", "continue", "resolve", "abandon", "none"}
DIRECTOR_TURN_MODES = {"setup", "progress", "escalate", "resolve", "transition"}
DIRECTOR_ROUTE_KEYS = {"none", "engage", "escape", "investigate", "negotiate", "acquire", "other"}
DIRECTOR_PLANNER_TIMEOUT_SECONDS = float(os.getenv("DIRECTOR_LLM_TIMEOUT", "35"))
_DIRECTOR_LEGACY_MAX_TOKENS = os.getenv("DIRECTOR_LLM_MAX_TOKENS")
DIRECTOR_EVENT_MAX_TOKENS = int(os.getenv(
    "DIRECTOR_EVENT_MAX_TOKENS", _DIRECTOR_LEGACY_MAX_TOKENS or "350"
))
DIRECTOR_PROGRESSION_MAX_TOKENS = int(os.getenv(
    "DIRECTOR_PROGRESSION_MAX_TOKENS",
    os.getenv("DIRECTOR_EVENT_UPDATE_MAX_TOKENS", _DIRECTOR_LEGACY_MAX_TOKENS or "450"),
))
DIRECTOR_PAYOFF_MAX_TOKENS = int(os.getenv(
    "DIRECTOR_PAYOFF_MAX_TOKENS", _DIRECTOR_LEGACY_MAX_TOKENS or "250"
))
DIRECTOR_STAGE_MAX_TOKENS = int(os.getenv(
    "DIRECTOR_STAGE_MAX_TOKENS", _DIRECTOR_LEGACY_MAX_TOKENS or "320"
))
DIRECTOR_HOOK_MAX_TOKENS = int(os.getenv(
    "DIRECTOR_HOOK_MAX_TOKENS", _DIRECTOR_LEGACY_MAX_TOKENS or "220"
))
DIRECTOR_CAUSAL_MAX_TOKENS = int(os.getenv("DIRECTOR_CAUSAL_MAX_TOKENS", "1200"))
DIRECTOR_VIEWPOINT_MAX_TOKENS = int(os.getenv(
    "DIRECTOR_VIEWPOINT_MAX_TOKENS", os.getenv("DIRECTOR_COGNITION_MAX_TOKENS", "500")
))
DIRECTOR_PACING_MAX_TOKENS = int(os.getenv(
    "DIRECTOR_PACING_MAX_TOKENS", _DIRECTOR_LEGACY_MAX_TOKENS or "450"
))
PACING_REACT_MAX_TOOL_CALLS = 2
MEMORY_SEARCH_MAX_RESULTS = 8
INQUIRY_REACT_MAX_TOOL_CALLS = PACING_REACT_MAX_TOOL_CALLS
INQUIRY_MAX_TOKENS = int(os.getenv("INQUIRY_MAX_TOKENS", "350"))
DIRECTOR_SKELETON_MAX_TOKENS = int(os.getenv("DIRECTOR_SKELETON_MAX_TOKENS", "600"))
DIRECTOR_LLM_CONFIG = config_from_env("DIRECTOR_LLM")
DIRECTOR_CAUSAL_LLM_CONFIG = replace(DIRECTOR_LLM_CONFIG, timeout_seconds=None)
STATE_RECONCILE_LLM_CONFIG = replace(
    config_from_env("STATE_RECONCILE_LLM"),
    protocol=os.getenv("STATE_RECONCILE_LLM_PROTOCOL", "anthropic").strip().lower(),
    base_url=os.getenv(
        "STATE_RECONCILE_LLM_BASE_URL",
        os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1"),
    ).rstrip("/"),
    api_key=os.getenv(
        "STATE_RECONCILE_LLM_API_KEY",
        os.getenv(
            "ANTHROPIC_API_KEY",
            os.getenv(
                "ANTHROPIC_AUTH_TOKEN",
                os.getenv("CLAUDE_API_KEY", os.getenv("CLAUDE_OPUS_API_KEY", "")),
            ),
        ),
    ),
    model=os.getenv("STATE_RECONCILE_LLM_MODEL", "claude-3-5-haiku-latest"),
)
_CAUSAL_TASKS: dict[str, asyncio.Task] = {}
_NEXT_EVENT_TASKS: dict[str, asyncio.Task] = {}

# ---- 旧导演状态机常量（只用于读取历史状态，新的预规划链路不再维护）----
# 连续偏离多少轮就弃掉当前爽点、改跟玩家的路（实测微调）。
DIRECTOR_DRIFT_K = 3
# 爽点退场（兑现或废弃）后留白多少轮再孕育下一个。
DIRECTOR_COOLDOWN_TURNS = 3
# 注入给 GM 的导演块字数上限，防喧宾夺主。
DIRECTOR_INJECT_MAX_CHARS = 500
# 玩家连续配合（proximity 高）多少轮就强制上膛、当轮/次轮兑现（别晾着空转）。
DIRECTOR_CONVERGE_TURNS = 2
# 爽点养满多少轮仍未兑现就强制上膛催收（兜底，防不配合时无限拖）。
DIRECTOR_MAX_INCUBATE = 5
# proximity ≥ 此值算「本轮玩家在配合、朝爽点走」。
DIRECTOR_PROXIMITY_HI = 0.6


def init() -> None:
    store.init()


def _card(state: dict | None = None) -> dict:
    return (state or {}).get("story_card") or story_cards.get()


def get_story_card_info(session_id: str) -> dict:
    return story_cards.public(_card(_get(session_id)))


def create_session(
    name: str | None = None,
    user_id: str = store.DEFAULT_USER_ID,
    story_card_id: str = story_cards.DEFAULT_CARD_ID,
    memory_mode: str = "rag",
) -> str:
    card = story_cards.get(story_card_id)
    messages = [
        {
            "role": "system",
            "content": render_system_prompt("engine/narrative/system", card=card),
        }
    ]
    sid = store.create(
        name or card["default_save_name"], messages, user_id, story_card=card, memory_mode=memory_mode
    )
    _get(sid)
    return sid


def exists(session_id: str) -> bool:
    return session_id in _CACHE or store.exists(session_id)


def owned_by(session_id: str, user_id: str) -> bool:
    return store.owned_by(session_id, user_id)


def _state_from_persisted(session_id: str, data: dict) -> dict:
    """Build the mutable game state used by the legacy engine from a DB row."""
    # 老存档可能含剧情 Agent 生成的状态面板和灵光提示；它们都不是剧情事实。
    # 喂给模型前仅在内存中剥掉，存档原文保持不变。
    for m in data["messages"]:
        if m.get("role") == "assistant":
            m["content"] = _narrative_history_content(m["content"])
    return {
        "session_id": session_id,
        "story_card": data["story_card"],
        "messages": data["messages"],
        "transcript": data["transcript"],
        "turns": data["turns"],
        "character_state": data.get("character_state", {}),
        "world_memory": data.get("world_memory", []),
        "memory_mode": data.get("memory_mode", "rag"),
        "stm": data.get("stm", []),
        "memory_selection": data.get("memory_selection", []),
        "world_entities": data.get("world_entities", {}) or {},
        "inventory": data.get("inventory", []),
        "director_state": data.get("director_state", {}) or {},
        "stage_summary": data.get("stage_summary", "") or "",
        "summary_turn": int(data.get("summary_turn") or 0),
        "_injected": [],
    }


def reload_persisted_state(session_id: str) -> dict | None:
    """Replace this process's cached copy with the latest committed DB state.

    Temporal Workers commit in a separate process, so evicting their local
    cache cannot refresh the API process. Read endpoints use this function at
    their request boundary after a Workflow may have advanced the save.
    """
    data = store.load(session_id)
    if data is None:
        _CACHE.pop(session_id, None)
        return None
    _CACHE[session_id] = _state_from_persisted(session_id, data)
    return _CACHE[session_id]


def _get(session_id: str) -> dict | None:
    """取活跃状态，缓存未命中则从库加载。"""
    if session_id in _CACHE:
        return _CACHE[session_id]
    return reload_persisted_state(session_id)


def get_transcript(session_id: str) -> list[dict] | None:
    """读档时取展示用的完整剧情。"""
    state = _get(session_id)
    return None if state is None else state["transcript"]


def _narrative_context_messages(state: dict) -> list[dict]:
    """Build the prose Agent context without discarding persisted history."""
    stored = state.get("messages") or []
    if not stored:
        return []
    messages = [stored[0]]
    if agemem.enabled(state):
        if context := agemem.render(state.get("stm", [])):
            messages.append({"role": "system", "content": "【短期上下文】\n" + context})
        return messages
    if state.get("stage_summary"):
        messages.append(
            {
                "role": "system",
                "content": render_prompt('shared/stage_summary', summary=state['stage_summary']),
            }
        )
    keep = NARRATIVE_RECENT_RAW_ROUNDS * 2
    messages.extend(stored[1:][-keep:])
    return messages


async def _run_character_setting_agent(state: dict, user_input: str) -> dict:
    """Generate the NPC-to-protagonist relation setting for the next event."""
    previous = _dynamic_director_state(state.get("director_state"))
    event = previous.get("event") if isinstance(previous.get("event"), dict) else {}
    narrations = [
        str(item.get("text") or "")
        for item in (state.get("transcript") or [])
        if item.get("role") == "narration"
    ][-3:]
    content = render_prompt(
        'observation/character/user',
        event_core=str(event.get('core') or '（暂无）'),
        recent_story=(_story_context(state) if agemem.enabled(state) else '\n\n'.join(narrations)) or '（暂无）',
        user_input=user_input or '（暂无）',
    )
    try:
        raw = await complete_chat(
            [
                {
                    "role": "system",
                    "content": render_system_prompt(
                        "observation/character/system", card=_card(state)
                    ),
                },
                {"role": "user", "content": content},
            ],
            temperature=0.25,
            max_tokens=260,
            config=DIRECTOR_LLM_CONFIG,
            request_type="character_setting",
            session_id=state.get("session_id"),
            turn=int(state.get("turns") or 0) + 1,
        )
        result = _extract_json_object(raw) or {}
    except Exception:  # noqa: BLE001
        _LOG.exception("character setting agent failed for session %s", state.get("session_id"))
        result = {}
    return {
        "reason": _clean_text(result.get("reason"), 360),
        "attitude": _clean_text(result.get("attitude"), 240),
        "goal": _clean_text(result.get("goal"), 360),
    }


async def prepare_opening(session_id: str) -> list[dict]:
    """Initialize the first event models, then build opening narrative messages."""
    state = _get(session_id)
    if state is None:
        raise ValueError("存档不存在")
    state["_pending_director_prev"] = copy.deepcopy(state.get("director_state") or {})
    try:
        world_context = constraints.director_context(session_id, "")
        recalled_memories = _compact_memories(await agemem.retrieve(state, "新存档开场") if agemem.enabled(state) else state.get("world_memory") or [])
        character_setting = await _run_character_setting_agent(
            state, "（新存档开场，玩家尚未行动）"
        )
        state["director_state"] = {
            **_dynamic_director_state(state.get("director_state")),
            "character_setting": character_setting,
        }
        # 每个新存档开局都由引导层预置一个冲突种子，再交给事件 Agent创建首个事件。
        await _generate_conflict_guidance(
            session_id,
            0,
            {"conflict_present": False, "reason": "新存档开局"},
            0,
        )
        foundation = await _ensure_event_foundation(
            state, "（新存档开场）", world_context, recalled_memories
        )
        state["director_state"] = foundation
        director_state = await _plan_director_turn(
            state, "（新存档开场，玩家尚未行动）", world_context, recalled_memories,
            event_just_created=True,
        )
        state["director_state"] = director_state
        inject = _injection(state, None)
        world_constraints = constraints.opening_constraints(session_id)
        messages = _narrative_context_messages(state)
        parts = [
            world_constraints.rstrip(),
            inject.rstrip(),
            _render_event_models(director_state).rstrip(),
            _render_director_plan(director_state, world_context).rstrip(),
            OPENING_PROMPT,
        ]
        messages.append({"role": "user", "content": "\n\n".join(p for p in parts if p)})
        return _inject_story_seed_messages(messages, session_id, "narrative")
    except Exception:
        rollback_prepared_action(session_id)
        raise


_STATUS_RE = re.compile(r"《状态》(.*?)《/状态》", re.S)
_OBJECTS_RE = re.compile(r"《物件》(.*?)《/物件》", re.S)
_HINT_RE = re.compile(r"〔.*?〕", re.S)


def _narration_body(text: str) -> str:
    """剥掉《状态》《物件》块与〔灵光提示〕，只留纯叙事正文。"""
    text = _STATUS_RE.sub("", text)
    text = _OBJECTS_RE.sub("", text)
    text = _HINT_RE.sub("", text)
    return text.strip()


def _strip_hint(text: str) -> str:
    """剥掉末尾的〔灵光一现…〕提示块，保留正文与其他结构化块。

    专供喂给 LLM 的历史：灵光提示是给玩家的备选方向，不是已发生的剧情。
    若原样留在 assistant 历史里，模型会把它当作"自己说过的事实"回引——
    尤其玩家给模糊指令时，会就近把没被选中的选项/人物缝进正文当真事（幻觉）。
    只剥末尾那一处〔…〕（系统契约保证提示是最后一行且整段唯一），
    以防误删正文里偶发的全角括号内容。幂等：无提示时原样返回。
    """
    matches = list(_HINT_RE.finditer(text))
    if not matches:
        return text
    last = matches[-1]
    return (text[: last.start()] + text[last.end() :]).rstrip()


def _narrative_history_content(text: str) -> str:
    """Keep prose and object context, but never feed model-authored state back in."""
    return _STATUS_RE.sub("", _strip_hint(text)).strip()


def _latest_block(transcript: list[dict], pattern: "re.Pattern") -> str | None:
    """从最近一条 narration 里按 pattern 提取块内容；没有则 None。"""
    for blk in reversed(transcript):
        if blk.get("role") == "narration":
            m = pattern.search(blk.get("text", ""))
            if m:
                return m.group(1)
    return None


def _split_top_level(val: str) -> list[str]:
    """按顿号/逗号拆分，但忽略成对括号（全角/半角）内部的分隔符。"""
    parts, buf, depth = [], [], 0
    for ch in val:
        if ch in "（(":
            depth += 1
            buf.append(ch)
        elif ch in "）)":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch in "、,，" and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return parts


async def reconcile_character_state_from_text(
    session_id: str, assistant_content: str
) -> dict:
    """Extract only explicitly stated state changes from the latest narration."""
    state = _get(session_id)
    if state is None:
        raise ValueError("存档不存在")
    current = dict(state.get("character_state") or {})
    fields = dict(story_cards.field_labels(_card(state)))
    prompt = render_prompt(
        'observation/state/user',
        fields=_stable_json(fields),
        current_state=_stable_json({k: current.get(k, '') for k in fields}),
        narrative=_narration_body(assistant_content),
    )
    raw = await complete_chat(
        [
            {"role": "system", "content": render_prompt('observation/state/system')},
            {"role": "user", "content": prompt},
        ],
        temperature=0,
        max_tokens=300,
        config=STATE_RECONCILE_LLM_CONFIG,
        request_type="state_reconcile",
        session_id=session_id,
        turn=int(state.get("turns") or 0),
    )
    result = _extract_json_object(raw) or {}
    proposed = result.get("updates") if isinstance(result.get("updates"), dict) else {}
    evidence = result.get("evidence") if isinstance(result.get("evidence"), dict) else {}
    updates = {}
    clean_evidence = {}
    for key in fields:
        value = proposed.get(key)
        if not isinstance(value, str) or not value.strip() or value.strip() == str(current.get(key) or "").strip():
            continue
        updates[key] = value.strip()
        quote = evidence.get(key)
        if isinstance(quote, str):
            clean_evidence[key] = quote
        elif isinstance(quote, list) and all(isinstance(part, str) for part in quote):
            clean_evidence[key] = "……".join(quote)
    merged = dict(current)
    merged.update(updates)
    merged["turn"] = int(state.get("turns") or 0)
    merged["updated_at"] = time.time()
    state["character_state"] = merged
    store.save_character_state(session_id, merged)
    return {"character_state": merged, "updates": updates, "evidence": clean_evidence}


async def reconcile_location_state(
    session_id: str, action: str, assistant_content: str, *, turn: int
) -> bool:
    """Use one structured LLM request to maintain the player's location state."""
    snap = store.world_snapshot(session_id)
    if not snap:
        return False
    locations = []
    for row in snap["locations"]:
        locations.append({
            "id": row["id"],
            "name": row["name"],
            "aliases": list((snap.get("location_aliases") or {}).get(row["id"], ())),
            "sites": list((snap.get("site_aliases") or {}).get(row["id"], {})),
        })
    current = snap["location"]
    prompt = render_prompt(
        "observation/location/user",
        current_location=_stable_json({
            "location_id": current["location_id"],
            "location_name": current["location_name"],
            "site_name": current["site_name"],
            "intended_destination_id": current["intended_destination_id"],
        }),
        locations=_stable_json(locations),
        action=action,
        narrative=_narration_body(assistant_content),
    )
    try:
        raw = await complete_chat(
            [
                {"role": "system", "content": render_prompt("observation/location/system")},
                {"role": "user", "content": prompt},
            ],
            temperature=0,
            max_tokens=260,
            config=DIRECTOR_LLM_CONFIG,
            request_type="location_state",
            session_id=session_id,
            turn=turn,
        )
        decision = _extract_json_object(raw)
        return constraints.apply_location_state(session_id, decision or {})
    except Exception:  # noqa: BLE001
        _LOG.exception(
            "location state reconciliation failed for session %s turn %s",
            session_id,
            turn,
        )
        return False


def _character_state_dossier(character_state: dict, card: dict | None = None) -> str:
    """把最新版主角状态拼成独立约束串。空则返回 ""。"""
    if not character_state:
        return ""
    lines = []
    for key, label in story_cards.field_labels(card):
        val = (character_state.get(key) or "").strip()
        if val:
            lines.append(f"{label}：{val}")
    if not lines:
        return ""
    body = "\n".join(lines)
    return render_prompt('shared/character_state', body=body)


# ---- 物品影子库：解析、冷热划分、召回、注入 ----

# 名称归一化：去掉括号（属性）、去掉 ——归属 后缀、去掉 ×N 数量、去空白，取主名。
_QTY_RE = re.compile(r"[×x]\s*\d+\s*$")


def _norm_name(raw: str) -> str:
    """把带属性/归属/数量的物件描述归一到"主名"，用于跨回合匹配与正文子串命中。"""
    s = raw.strip()
    # 先切掉 ——归属（《物件》行是 名称（属性）——归属）
    s = re.split(r"——|—{1,2}|--", s, maxsplit=1)[0]
    # 去掉第一个括号及其后所有内容（属性）
    for op in ("（", "("):
        idx = s.find(op)
        if idx != -1:
            s = s[:idx]
    s = _QTY_RE.sub("", s)
    return s.strip()


def _parse_panel_items(
    status: str | None, objects: str | None, card: dict | None = None
) -> list[dict]:
    """从故事卡定义的物品持有栏与《物件》块解析带属性的物件。

    返回 [{name, attrs, kind, whereabouts}]：
    - resources 类型栏里带括号的条目入库，kind 使用故事卡字段标签
    - equipment 类型栏非空条目入库，支持多个装备用顿号/逗号分隔
    - 《物件》整行 → kind="物件"（attrs 取括号内容，name 取主名）
    寻常消耗品（无括号资源）不入库。
    """
    parsed: list[dict] = []
    item_fields = {
        field["label"]: field["kind"]
        for field in (card or story_cards.get())["status_fields"]
        if field["kind"] in {"resources", "equipment"}
    }

    def _attrs_of(text: str) -> str:
        for op, cl in (("（", "）"), ("(", ")")):
            i = text.find(op)
            if i != -1:
                j = text.find(cl, i)
                return text[i + 1: j if j != -1 else len(text)].strip()
        return ""

    if status:
        for line in status.splitlines():
            line = line.strip()
            m = re.match(r"^(.+?)[：:]\s*(.*)$", line)
            if not m:
                continue
            field, val = m.group(1).strip(), m.group(2).strip()
            if field not in item_fields:
                continue
            if not val or val in ("无", "暂无", "无。"):
                continue
            if item_fields[field] == "resources":
                for part in _split_top_level(val):
                    part = part.strip()
                    if part and ("（" in part or "(" in part):
                        parsed.append(
                            {
                                "name": _norm_name(part),
                                "attrs": _attrs_of(part),
                                "kind": field,
                                "whereabouts": "随身",
                            }
                        )
            else:
                for part in _split_top_level(val):
                    part = part.strip()
                    if part and part not in ("无", "暂无", "无。"):
                        parsed.append(
                            {
                                "name": _norm_name(part),
                                "attrs": _attrs_of(part),
                                "kind": field,
                                "whereabouts": "随身",
                            }
                        )

    if objects:
        for line in objects.splitlines():
            line = line.strip()
            if line:
                chunks = re.split(r"——|—{1,2}|--", line, maxsplit=1)
                whereabouts = chunks[1].strip() if len(chunks) > 1 else ""
                parsed.append({
                    "name": _norm_name(line),
                    "attrs": _attrs_of(line),
                    "kind": "物件",
                    "whereabouts": whereabouts,
                })

    return parsed


def _character_state_status_text(state: dict) -> str:
    """Serialize the state calibrator's canonical snapshot for inventory parsing."""
    current = state.get("character_state") or {}
    return "\n".join(
        f"{label}：{current[key]}"
        for key, label in story_cards.field_labels(_card(state))
        if str(current.get(key) or "").strip()
    )


def _reconcile_inventory(state: dict, narration: str, status_text: str) -> None:
    """Reconcile inventory from calibrated state plus the narrative object block.

    - last_turn 只由"正文子串命中"刷新（见 _touch_by_narration），此处新物落库时
      记一次 last_turn=当前turn（首次获得也算"用到"）。注入 ≠ 用到，故不在别处刷。
    - 失去判定：只针对"上回合注入过（热+召回）却在本回合面板消失"的物品，移除之；
      纯冷物品（本就不在场景/prompt）不受影响，绝不误删。
    """
    inv = state["inventory"]
    turn = state["turns"]  # commit 里已 +1，此处即本回合序号
    objects = _OBJECTS_RE.search(narration)
    parsed = _parse_panel_items(
        status_text,
        objects.group(1) if objects else None,
        _card(state),
    )

    by_name = {it["name"]: it for it in inv}
    present = set()
    for p in parsed:
        name = p["name"]
        if not name:
            continue
        present.add(name)
        cur = by_name.get(name)
        if cur is None:
            item = {
                "id": uuid.uuid4().hex,
                "name": name,
                "attrs": p["attrs"],
                "kind": p["kind"],
                "whereabouts": p.get("whereabouts", ""),
                "last_turn": turn,
            }
            inv.append(item)
            by_name[name] = item
        else:
            # 已知物：补全空属性、更新 kind（拥有关系可能迁移到物品持有栏）
            if p["attrs"] and not cur.get("attrs"):
                cur["attrs"] = p["attrs"]
            if p["kind"]:
                cur["kind"] = p["kind"]
            if "whereabouts" in p:
                cur["whereabouts"] = p.get("whereabouts", "")

    # 失去：上回合注入过、本回合面板里没有了 → LLM 已从面板移除 → 移除出库
    injected = set(state.get("_injected") or [])
    if injected:
        lost = injected - present
        if lost:
            state["inventory"] = [it for it in inv if it["name"] not in lost]

    # 正文子串命中刷新 last_turn（含刚入库的新物再确认一次）
    _touch_by_narration(state, narration)


def _touch_by_narration(state: dict, narration: str) -> None:
    """保温信号：物品的归一化名若在本回合"正文"里被子串命中，则 last_turn=当前turn。

    只看剧情正文（不含面板/提示），因为"剧情在用它"才算热；被注入进 prompt 不算。
    """
    body = _narration_body(narration)
    if not body:
        return
    turn = state["turns"]
    for it in state["inventory"]:
        name = it.get("name") or ""
        if name and name in body:
            it["last_turn"] = turn


def _hot_cold(inv: list[dict], turn: int) -> tuple[list[dict], list[dict]]:
    """按最近相关回合划分热/冷：turn - last_turn < HOT_TURNS 为热，其余为冷。"""
    hot, cold = [], []
    for it in inv:
        if turn - int(it.get("last_turn", 0)) < HOT_TURNS:
            hot.append(it)
        else:
            cold.append(it)
    return hot, cold


def _cand_text(it: dict) -> str:
    """召回用的候选文本：名 + 属性 + 下落。"""
    attrs = it.get("attrs") or ""
    whereabouts = it.get("whereabouts") or ""
    return f"{it.get('name', '')}　{attrs}　{whereabouts}".strip()


def _recall_cold(state: dict, cold: list[dict], action: str) -> list[dict]:
    """冷变热：对玩家输入做语义召回，命中的冷物品 last_turn 刷新为当前turn（升回热）。

    embedding 不可用时 embed.recall 返回 []，等价于"不召回"。
    """
    if not cold or not action:
        return []
    idxs = embed.recall(action, [_cand_text(it) for it in cold],
                        top_k=RECALL_TOP_K, threshold=RECALL_THRESHOLD)
    recalled = [cold[i] for i in idxs]
    turn = state["turns"]
    for it in recalled:
        it["last_turn"] = turn
    return recalled


def _item_line(it: dict) -> str:
    """把一件物品拼成档案行：名称（属性） 类别/下落。"""
    name = it.get("name", "")
    attrs = it.get("attrs") or ""
    kind = it.get("kind") or ""
    whereabouts = it.get("whereabouts") or ""
    head = f"{name}（{attrs}）" if attrs else name
    meta = []
    if kind:
        meta.append(f"类别：{kind}")
    if whereabouts:
        meta.append(f"下落：{whereabouts}")
    return f"- {head}　{'　'.join(meta)}" if meta else f"- {head}"


def _inventory_dossier(active: list[dict]) -> str:
    """把当前相关物品（热+召回）拼成"当前物品档案"约束串。空则 ""。"""
    if not active:
        return ""
    lines = "\n".join(_item_line(it) for it in active)
    return render_prompt('shared/inventory', lines=lines)


def _memory_text(mem: dict) -> str:
    """召回/注入用的记忆文本。"""
    if mem.get("type") == "qa":
        q = (mem.get("q") or "").strip()
        a = (mem.get("a") or "").strip()
        return f"问：{q}　答：{a}" if q else a
    return (mem.get("text") or "").strip()


def _memory_candidate(mem: dict) -> str:
    entities = " ".join(str(e) for e in mem.get("entities") or [])
    return f"{mem.get('type', '')} {entities} {_memory_text(mem)}".strip()


def _stable_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _compact_memories(items: list[dict]) -> list[dict]:
    compact = []
    for item in items:
        memory_id = str(item.get("id") or "").strip()
        text = _memory_text(item)
        if memory_id and text:
            compact.append({"id": memory_id, "type": item.get("type") or "plot", "text": text})
    return sorted(compact, key=lambda row: row["id"])


def _num(val, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _fallback_memories(world_memory: list[dict]) -> list[dict]:
    """embedding 不可用时退回最近且较重要的记忆，保证长期事实不完全断供。"""
    items = sorted(
        world_memory,
        key=lambda m: (_num(m.get("importance")), _num(m.get("ts"))),
        reverse=True,
    )
    return items[:WORLD_MEMORY_RECALL_TOP_K]


def _recall_world_memory(state: dict, query: str) -> list[dict]:
    """按玩家输入与最近场景召回世界记忆。"""
    if agemem.enabled(state):
        return state.get("memory_selection", [])
    world_memory = state.get("world_memory") or []
    if not world_memory:
        return []
    candidates = [_memory_candidate(m) for m in world_memory]
    idxs = embed.recall(
        query,
        candidates,
        top_k=WORLD_MEMORY_RECALL_TOP_K,
        threshold=WORLD_MEMORY_RECALL_THRESHOLD,
    )
    if not idxs:
        return _fallback_memories(world_memory)
    return [world_memory[i] for i in idxs]


def _search_world_memory_by_keywords(
    state: dict, keywords: list[str] | str, limit: int = MEMORY_SEARCH_MAX_RESULTS
) -> list[str]:
    """Search durable memories by literal keywords and return text only."""
    raw_keywords = [keywords] if isinstance(keywords, str) else keywords
    normalized: list[str] = []
    for keyword in raw_keywords if isinstance(raw_keywords, list) else []:
        value = str(keyword or "").strip().casefold()
        if value and value not in normalized:
            normalized.append(value[:64])
        if len(normalized) >= 6:
            break
    if not normalized:
        return []

    matches = []
    for index, memory in enumerate(state.get("world_memory") or []):
        text = _memory_text(memory)
        if not text:
            continue
        candidate = _memory_candidate(memory).casefold()
        hit_count = sum(keyword in candidate for keyword in normalized)
        if hit_count:
            matches.append((
                hit_count,
                _num(memory.get("importance")),
                _num(memory.get("turn"), _num(memory.get("ts"))),
                -index,
                text,
            ))
    matches.sort(reverse=True)
    results: list[str] = []
    for *_score, text in matches:
        if text not in results:
            results.append(text)
        if len(results) >= max(1, min(int(limit), MEMORY_SEARCH_MAX_RESULTS)):
            break
    return results


def _world_memory_dossier(items: list[dict]) -> str:
    """把召回到的长期记忆拼成约束串，注入后续生成。空则返回 ""。"""
    if not items:
        return ""
    lines: list[str] = []
    used = 0
    for entry in items:
        text = _memory_text(entry)
        if not text:
            continue
        # 状态型标为「现状」，事件型标发生回合，避免 GM 把既往事件误当正在发生
        if entry.get("scope") == "state":
            tag = "现状"
        elif entry.get("scope") == "event":
            turn = entry.get("turn")
            tag = f"事件·第{turn}回合" if turn is not None else "事件"
        else:
            tag = entry.get("type") or "plot"
        line = f"- [{tag}] {text}"
        if used + len(line) > WORLD_MEMORY_INJECT_MAX_CHARS and lines:
            break
        lines.append(line)
        used += len(line)
    if not lines:
        return ""
    body = "\n".join(lines)
    return render_prompt('shared/world_memory', body=body)


def _injection(
    state: dict,
    action: str | None,
    memories: list[dict] | None = None,
) -> str:
    """行动/开场前注入的约束串：当前主角状态 + 当前物品档案（热+召回）+ 世界记忆。

    冷热按 turn - last_turn < HOT_TURNS 划分。有玩家输入时对冷物品做语义召回，
    命中者升回热并并入注入。把本次实际注入的物品名记入 state['_injected']，
    供下回合 _reconcile 判定"注入过却从面板消失=失去"。
    """
    inv = state["inventory"]
    turn = state["turns"]
    hot, cold = _hot_cold(inv, turn)
    recalled = _recall_cold(state, cold, action or "")
    active = hot + recalled
    state["_injected"] = [it["name"] for it in active]
    if memories is None:
        query = "\n\n".join(p for p in (action or "", _story_context(state)) if p)
        memories = _recall_world_memory(state, query)
    return (
        _character_state_dossier(state.get("character_state") or {}, _card(state))
        + _inventory_dossier(active)
        + _world_memory_dossier(memories)
    )


async def prepare_action(session_id: str, action: str) -> list[dict]:
    """Plan the current turn, then build messages for the narrative agent.

    The director runs synchronously before prose generation. Its validated
    skeleton is a separate system message, never part of player-authored
    history. Only selected objective facts are exposed to the GM.
    """
    state = _get(session_id)
    state["_pending_director_prev"] = copy.deepcopy(state.get("director_state") or {})
    try:
        world_constraints = constraints.action_constraints(session_id, action)
        world_context = constraints.director_context(session_id, action)
        previous = _dynamic_director_state(state.get("director_state"))
        character_setting = await _run_character_setting_agent(state, action)
        state["director_state"] = {
            **previous,
            "character_setting": character_setting,
        }
        previous = _dynamic_director_state(state.get("director_state"))
        event_core = ((previous.get("event") or {}).get("core") or "").strip()
        latest_scene = _story_context(state, latest=True)
        recall_query = "\n\n".join(part for part in (event_core, latest_scene, action) if part)
        recalled_memories = await agemem.retrieve(state, "\n\n".join(part for part in (event_core, action) if part)) if agemem.enabled(state) else _recall_world_memory(state, recall_query)
        event_just_created = _event_requires_new(previous)
        # 无事件过渡轮：上一事件"刚结束"（resolved/abandoned）且尚无孵好的
        # next_event_seed 可消费。此时不同步补生成事件（否则玩家要干等），改走极简
        # 无事件链路：只跑节奏 Agent 判意图 + 剧情 Agent 写正文，正文只吃「世界约束+
        # 玩家输入」，不受刚结束事件影响；判完意图后异步孵化下一事件（下一轮生效）。
        # 注意只认"刚结束的事件"，不含 event=None（新局/迁移）——后者仍走同步冷路径，
        # 那条路本就以玩家输入建首个事件，不会与旧冲突重合。
        prev_event = previous.get("event") if isinstance(previous.get("event"), dict) else None
        event_just_ended = bool(prev_event and prev_event.get("status") in {"resolved", "abandoned"})
        if event_just_ended and not previous.get("next_event_seed"):
            return await _prepare_action_eventless(
                state, action, world_constraints, previous
            )
        foundation = await _ensure_event_foundation(
            state, action, world_context, _compact_memories(recalled_memories)
        )
        state["director_state"] = foundation
        director_state = await _plan_director_turn(
            state, action, world_context, recalled_memories,
            event_just_created=event_just_created,
        )
        state["director_state"] = director_state
        selected_memories = recalled_memories if agemem.enabled(state) else (director_state.get("current_plan") or {}).get("selected_memories") or []
        inject = _injection(state, action, selected_memories)
        parts = [
            world_constraints.rstrip(),
            inject.rstrip(),
            _render_event_models(director_state).rstrip(),
            _render_director_plan(director_state, world_context).rstrip(),
            render_prompt('engine/narrative/action', action=action),
        ]
        content = "\n\n".join(part for part in parts if part)
        messages = _narrative_context_messages(state)
        messages.append({"role": "user", "content": content})
        return _inject_story_seed_messages(messages, session_id, "narrative")
    except Exception:
        rollback_prepared_action(session_id)
        raise


async def _prepare_action_eventless(
    state: dict,
    action: str,
    world_constraints: str,
    previous: dict,
) -> list[dict]:
    """无事件过渡轮的极简链路：节奏 Agent 判意图 → 剧情 Agent 写正文。

    - 只跑节奏 Agent（判玩家意图），跳过推进/钩子/骨架 Agent。
    - 判完意图后，以「玩家输入+意图」为主异步孵化下一事件（下一轮生效）。
    - 正文只吃「世界约束 + 主角档案 + 玩家输入」，不拼事件模型/导演骨架，
      不受刚结束事件影响。
    - current_plan 置 None，event 保留原样（已 resolved）。
      若仍有阶段目标，回合后审计只检查阶段是否已经完成。
    """
    session_id = state.get("session_id")
    pacing_result, _pacing_meta = await _run_pacing_agent(state, action, previous)
    if pacing_result is None:
        pacing_result = _fallback_director_pacing(previous, action)
    pacing_decision = _sanitize_pacing_decision(pacing_result, previous, action)
    intent = pacing_decision.get("intent") or {}

    # 本轮不做事件规划：显式清空 current_plan，让 commit 安全早退。
    director_state = dict(previous)
    director_state["current_plan"] = None
    director_state["intent"] = intent
    state["director_state"] = _preserve_story_seed(state, director_state)

    # 以玩家输入+意图为主，异步孵化下一事件（不阻塞本轮正文）。
    _schedule_eventless_event_generation(state, action, intent)

    inject = _injection(state, action)
    parts = [
        world_constraints.rstrip(),
        inject.rstrip(),
        render_prompt('engine/narrative/action', action=action),
    ]
    content = "\n\n".join(part for part in parts if part)
    messages = _narrative_context_messages(state)
    messages.append({"role": "user", "content": content})
    return _inject_story_seed_messages(
        messages, state.get("session_id"), "narrative"
    )


def _recent_scene(transcript: list[dict]) -> str:
    """取最近若干条 narration 的纯正文，作为问询的"当前情境"。"""
    bodies: list[str] = []
    for blk in reversed(transcript):
        if blk.get("role") == "narration":
            body = _narration_body(blk.get("text", ""))
            if body:
                bodies.append(body)
            if len(bodies) >= INQUIRY_SCENE_TURNS:
                break
    bodies.reverse()
    return "\n\n".join(bodies)


def _latest_scene(transcript: list[dict], limit: int = 300) -> str:
    for block in reversed(transcript):
        if block.get("role") == "narration":
            return _narration_body(block.get("text", ""))[-limit:]
    return ""


def _story_context(state: dict, *, latest=False, before_turn=None) -> str:
    if agemem.enabled(state):
        return agemem.render(state.get("stm", []), before_turn=before_turn)
    transcript = state.get("transcript") or []
    return _latest_scene(transcript) if latest else _recent_scene(transcript)


def messages_for_inquiry(session_id: str, question: str) -> list[dict]:
    """构造用于"世界记忆"问询的独立消息数组（不复用 GM 历史）。

    初始输入只含当前情境、知识边界和问题。长期记忆由问询 Agent 在
    ReAct 循环中按需调用 search_memory，避免预先塞入无关召回结果。
    """
    state = _get(session_id)
    scene = _story_context(state)
    knowledge = constraints.inquiry_constraints(session_id)
    messages = [
        {
            "role": "system",
            "content": render_system_prompt("memory/inquiry/system", card=_card(state)),
        }
    ]
    if knowledge:
        messages.append({"role": "system", "content": knowledge.rstrip()})
    parts = []
    if scene:
        parts.append(render_prompt('memory/inquiry/scene', scene=scene))
    parts.append(render_prompt('memory/inquiry/question', question=question))
    messages.append({"role": "user", "content": "\n\n".join(parts)})
    return messages


async def run_inquiry_react(
    session_id: str, question: str
) -> tuple[str, list[dict]]:
    """Answer an inquiry through the same bounded keyword-memory tool loop."""
    state = _get(session_id)
    if state is None:
        raise ValueError("存档不存在")
    messages = messages_for_inquiry(session_id, question)
    if agemem.enabled(state):
        memories = await agemem.retrieve(state, question, persist=False)
        system = messages[0]["content"]
        start, end = system.index("# 记忆搜索工具（ReAct）"), system.index("# 最终输出")
        messages[0]["content"] = system[:start] + "根据提供的长期记忆和当前知识边界回答。\n" + system[end:]
        messages.append({"role": "user", "content": _world_memory_dossier(memories)})
        raw = await complete_chat(messages, temperature=0.2, max_tokens=INQUIRY_MAX_TOKENS, request_type="inquiry", session_id=session_id, turn=state["turns"])
        answer = str((_extract_json_object(raw) or {}).get("answer") or "").strip()
        if not answer:
            raise ValueError("问询 Agent 未返回 answer")
        return answer, []
    tool_calls: list[dict] = []
    for _step in range(INQUIRY_REACT_MAX_TOOL_CALLS + 1):
        raw = await complete_chat(
            messages,
            temperature=0.2,
            max_tokens=INQUIRY_MAX_TOKENS,
            request_type="inquiry",
            session_id=session_id,
            turn=int(state.get("turns") or 0),
        )
        result = _extract_json_object(raw)
        if result is None:
            answer = _clean_markdown(raw)
            if answer:
                return answer, tool_calls
            raise ValueError("问询 Agent 返回了无效结果")
        keywords = _memory_search_tool_keywords(result)
        if keywords is None:
            answer = str(result.get("answer") or "").strip()
            if answer:
                return answer, tool_calls
            raise ValueError("问询 Agent 未返回 answer")
        if len(tool_calls) >= INQUIRY_REACT_MAX_TOOL_CALLS:
            raise RuntimeError("问询 Agent 超过记忆搜索次数上限")
        texts = _search_world_memory_by_keywords(state, keywords)
        observation = {
            "tool": "search_memory",
            "keywords": keywords,
            "results": texts,
        }
        tool_calls.append(observation)
        messages.extend(
            [
                {"role": "assistant", "content": _stable_json(result)},
                {
                    "role": "user",
                    "content": (
                        render_prompt(
                            'memory/inquiry/tool_result', observation=_stable_json(observation)
                        )
                    ),
                },
            ]
        )
    raise RuntimeError("问询 Agent 超过记忆搜索次数上限")


async def commit(
    session_id: str,
    user_content: str | None,
    assistant_content: str,
    *,
    durable_postprocessing: bool = False,
) -> None:
    """把一轮对话写入会话历史 + transcript，并落盘。

    开场时 user_content 传 None：LLM 历史里放占位以保持交替，
    transcript 里则只记开场旁白（不显示占位）。
    """
    state = _get(session_id)
    next_turn = int(state["turns"]) + 1
    if user_content is not None:
        await reconcile_location_state(
            session_id, user_content, assistant_content, turn=next_turn
        )
    state.pop("_pending_director_prev", None)
    messages = state["messages"]
    transcript = state["transcript"]

    if user_content is None:
        messages.append({"role": "user", "content": "（开始这一世）"})
    else:
        messages.append({"role": "user", "content": user_content})
        transcript.append({"role": "player", "text": user_content})
    # 状态只能由状态校准 Agent维护；剧情历史不保留模型自行输出的状态块。
    # transcript 仍保存完整原文，以兼容旧存档和排查原始输出。
    messages.append(
        {
            "role": "assistant",
            "content": _narrative_history_content(assistant_content),
        }
    )
    transcript.append({"role": "narration", "text": assistant_content})

    state["turns"] += 1
    if agemem.enabled(state):
        agemem.append_turn(state, user_content, _narration_body(assistant_content), state["turns"])
    else:
        _trim(state)
    try:
        await reconcile_character_state_from_text(session_id, assistant_content)
    except Exception:  # noqa: BLE001
        # A failed calibration leaves the previous structured state intact and
        # must not discard an otherwise completed narrative turn.
        _LOG.exception(
            "character state reconciliation failed for session %s turn %s",
            session_id,
            state["turns"],
        )
    # Owned items come from the calibrated state. The narrative Agent may only
    # maintain the separate 《物件》 block for important unowned objects.
    _reconcile_inventory(state, assistant_content, _character_state_status_text(state))
    _finalize_director_state(state, assistant_content)
    if user_content is not None:
        constraints.advance_world_time(
            session_id, user_content, _narration_body(assistant_content)
        )
    store.save_state(
        session_id, state["messages"], state["transcript"], state["turns"],
        stm=state["stm"] if agemem.enabled(state) else None,
        queue_judge=not durable_postprocessing,
    )
    store.save_stage_summary(
        session_id, state.get("stage_summary") or "", int(state.get("summary_turn") or 0)
    )
    store.save_inventory(session_id, state["inventory"])
    store.save_director_state(session_id, state.get("director_state") or {})
    store.save_opportunity_reward_binding(
        session_id, (state.get("director_state") or {}).get("payoff_state")
    )
    store.save_opportunity_reward_binding(
        session_id, (state.get("director_state") or {}).get("last_payoff")
    )
    if durable_postprocessing:
        await _run_durable_postprocessing(
            session_id, user_content, assistant_content, state["turns"]
        )
    elif agemem.enabled(state):
        await _run_durable_postprocessing(session_id, user_content, assistant_content, state["turns"])
    else:
        _schedule_memory_extraction(session_id, user_content, assistant_content, state["turns"])
        _schedule_director_audit(session_id, user_content, assistant_content, state["turns"])
        _schedule_narrative_observer(session_id, user_content, assistant_content, state["turns"])


async def _run_durable_postprocessing(
    session_id: str,
    user_content: str | None,
    assistant_content: str,
    turn: int,
) -> None:
    """Run every state-affecting postprocessor before a Temporal CAS commit."""
    state = _CACHE.get(session_id)
    plan = _director_audit_snapshot(state)
    if not agemem.enabled(state or {}):
        await _extract_and_store_memory(session_id, user_content, assistant_content, turn)
    if isinstance(plan, dict):
        await _run_director_audit(
            session_id, user_content, assistant_content, turn, plan
        )
    await _run_narrative_observer(
        session_id, user_content, assistant_content, turn
    )
    if agemem.enabled(state or {}):
        await agemem.maintain(state, "维护本轮已发生的剧情事实和共享短期上下文")


async def wait_for_preparation_tasks(session_id: str) -> None:
    """Wait for causal/next-event work spawned while preparing a durable turn."""
    tasks = [
        task
        for task, info in list(background._TASKS.items())
        if info.get("session_id") == session_id and not task.done()
    ]
    if tasks:
        await asyncio.gather(*tasks)


def rollback_prepared_action(session_id: str) -> None:
    """Restore the director state when narrative generation never commits."""
    state = _get(session_id)
    if state is None or "_pending_director_prev" not in state:
        return
    state["director_state"] = state.pop("_pending_director_prev")


def _schedule_memory_extraction(
    session_id: str,
    user_content: str | None,
    assistant_content: str,
    turn: int,
) -> None:
    """后台提取长期记忆；没有运行中的事件循环时跳过，不影响主流程。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    background.track(
        loop.create_task(
            _extract_and_store_memory(session_id, user_content, assistant_content, turn)
        ),
        session_id,
        "memory_extract",
    )


def _schedule_narrative_observer(
    session_id: str,
    user_content: str | None,
    assistant_content: str,
    turn: int,
) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    background.track(
        loop.create_task(
            _run_narrative_observer(session_id, user_content, assistant_content, turn)
        ),
        session_id,
        "narrative_observer",
    )


async def _run_narrative_observer(
    session_id: str,
    user_content: str | None,
    assistant_content: str,
    turn: int,
) -> None:
    state = _CACHE.get(session_id)
    if not state:
        return
    director = _dynamic_director_state(state.get("director_state"))
    previous_streak = int(director.get("observer_no_conflict_turns") or 0)
    content = render_prompt(
        'observation/conflict/user',
        action=user_content or '（开场）',
        narrative=_narration_body(assistant_content),
    )
    try:
        raw = await complete_chat(
            [
                {
                    "role": "system",
                    "content": render_system_prompt(
                        "observation/conflict/system", card=_card(state)
                    ),
                },
                {"role": "user", "content": content},
            ],
            temperature=0.1,
            max_tokens=NARRATIVE_OBSERVER_MAX_TOKENS,
            config=DIRECTOR_LLM_CONFIG,
            request_type="narrative_observer",
            session_id=session_id,
            turn=turn,
        )
        result = _extract_json_object(raw) or {}
    except Exception:  # noqa: BLE001
        _LOG.exception("narrative observer failed for session %s turn %s", session_id, turn)
        return
    if not isinstance(result.get("conflict_present"), bool):
        return
    conflict_present = bool(result.get("conflict_present"))
    streak = 0 if conflict_present else previous_streak + 1
    state = _CACHE.get(session_id)
    if not state or int(state.get("turns") or 0) != turn:
        return
    director = _dynamic_director_state(state.get("director_state"))
    director["observer_no_conflict_turns"] = streak
    outputs = director.get("agent_outputs") if isinstance(director.get("agent_outputs"), dict) else {}
    outputs["observer"] = {
        "source": "llm",
        "model": DIRECTOR_LLM_CONFIG.model,
        "fallback_reason": "",
        "output": result,
    }
    director["agent_outputs"] = outputs
    state["director_state"] = director
    store.save_director_state(session_id, director)
    if streak >= NARRATIVE_OBSERVER_NO_CONFLICT_LIMIT and not director.get("event_guidance"):
        await _generate_conflict_guidance(session_id, turn, result, streak)


async def _generate_conflict_guidance(
    session_id: str, turn: int, observation: dict, streak: int
) -> None:
    """引导层消费观察结果，为下一事件生成冲突种子。"""
    state = _CACHE.get(session_id)
    if not state:
        return
    director = _dynamic_director_state(state.get("director_state"))
    if director.get("event_guidance"):
        return
    world_context = constraints.director_context(session_id, "")
    recent_story = _story_context(state)
    recent_events = [
        item for item in (director.get("event_history") or [])
        if isinstance(item, dict)
    ][-3:]
    current_event = director.get("event")
    if isinstance(current_event, dict):
        recent_events = (recent_events + [{
            "core": current_event.get("core", ""),
            "benefit": current_event.get("benefit", ""),
        }])[-3:]
    prompt = render_prompt(
        'guidance/conflict/user',
        streak=streak,
        observation=_stable_json(observation),
        recent_events=_stable_json(recent_events),
        world=_stable_json(world_context),
        character=_stable_json(state.get('character_state') or {}),
        recent_story=recent_story or '（暂无）',
    )
    try:
        raw = await complete_chat(
            [
                {
                    "role": "system",
                    "content": render_system_prompt(
                        "guidance/conflict/system", card=_card(state)
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.3,
            max_tokens=NARRATIVE_OBSERVER_MAX_TOKENS,
            config=DIRECTOR_LLM_CONFIG,
            request_type="guidance_conflict",
            session_id=session_id,
            turn=turn,
        )
        result = _extract_json_object(raw) or {}
    except Exception:  # noqa: BLE001
        _LOG.exception("guidance conflict generation failed for session %s", session_id)
        return
    seed = result.get("conflict_seed")
    if not isinstance(seed, str) or not seed.strip():
        return
    state = _CACHE.get(session_id)
    if not state or int(state.get("turns") or 0) != turn:
        return
    director = _dynamic_director_state(state.get("director_state"))
    if director.get("event_guidance"):
        return
    director["event_guidance"] = {"conflict_seed": seed.strip()}
    director["observer_no_conflict_turns"] = 0
    outputs = director.get("agent_outputs") if isinstance(director.get("agent_outputs"), dict) else {}
    outputs["guidance"] = {
        "source": "llm",
        "model": DIRECTOR_LLM_CONFIG.model,
        "fallback_reason": "",
        "output": result,
    }
    director["agent_outputs"] = outputs
    state["director_state"] = director
    store.save_director_state(session_id, director)


async def _extract_and_store_memory(
    session_id: str,
    user_content: str | None,
    assistant_content: str,
    turn: int,
) -> None:
    try:
        known = _recall_for_extraction(session_id, user_content, assistant_content)
        state = _CACHE.get(session_id)
        entities = dict((state or {}).get("world_entities") or {})
        raw = await complete_chat(
            [
                {
                    "role": "system",
                    "content": render_system_prompt(
                        "memory/extract/system", card=_card(state)
                    ),
                },
                {
                    "role": "user",
                    "content": _memory_extract_user_prompt(
                        user_content, assistant_content, turn, known, entities
                    ),
                },
            ],
            temperature=0.2,
            max_tokens=800,
            request_type="memory_extract",
            session_id=session_id,
            turn=turn,
        )
        # 解析并就地消解：更新 entities（建新实体 / 追加别名），给每条落 canonical_id
        items = _parse_extracted_memories(raw, turn, entities)
        if not items:
            return
        current = store.upsert_world_memory(session_id, items)
        if current is None:
            return
        store.save_world_entities(session_id, entities)
        if session_id in _CACHE:
            _CACHE[session_id]["world_memory"] = current
            _CACHE[session_id]["world_entities"] = entities
    except Exception:  # noqa: BLE001
        _LOG.exception("world memory extraction failed for session %s turn %s", session_id, turn)


def _recall_for_extraction(
    session_id: str, user_content: str | None, assistant_content: str
) -> list[dict]:
    """提取前召回与本轮最相关的已有记忆，供提取器判增量、避免复述重记。

    降级：embedding 不可用 / 无旧记忆 / 任何异常 → 返回 []，提取退回原始行为。
    """
    try:
        state = _CACHE.get(session_id)
        if not state:
            return []
        world_memory = state.get("world_memory") or []
        if not world_memory:
            return []
        query = f"{user_content or ''}\n{_narration_body(assistant_content)}".strip()
        candidates = [_memory_candidate(m) for m in world_memory]
        idxs = embed.recall(query, candidates, top_k=MEMORY_EXTRACT_RECALL_K, threshold=0.0)
        if not idxs:
            return []
        return [world_memory[i] for i in idxs]
    except Exception:  # noqa: BLE001
        _LOG.exception("recall for extraction failed for session %s", session_id)
        return []


def _memory_extract_user_prompt(
    user_content: str | None,
    assistant_content: str,
    turn: int,
    known_memories: list[dict] | None = None,
    known_entities: dict | None = None,
) -> str:
    status = _STATUS_RE.search(assistant_content)
    objects = _OBJECTS_RE.search(assistant_content)
    body = _narration_body(assistant_content)
    action = user_content if user_content is not None else "（开始这一世）"
    parts = []
    compact_known = _compact_memories(known_memories or [])
    if compact_known:
        parts.append(render_prompt('memory/extract/known', memories=_stable_json(compact_known)))
    parts.extend(
        [
            render_prompt('shared/player_action', action=action),
            render_prompt('shared/narration', body=body),
        ]
    )
    if status:
        parts.append(render_prompt('shared/status_panel', status=status.group(1).strip()))
    if objects:
        parts.append(render_prompt('memory/extract/objects', objects=objects.group(1).strip()))
    if known_entities:
        ent_lines = []
        for cid, ent in known_entities.items():
            if not isinstance(ent, dict):
                continue
            name = (ent.get("name") or "").strip()
            if not name:
                continue
            identity = (ent.get("identity") or "").strip()
            aliases = "、".join(ent.get("aliases") or [])
            desc = f"id={cid} 「{name}」"
            if identity:
                desc += f"：{identity}"
            if aliases:
                desc += f"（曾用别名：{aliases}）"
            ent_lines.append("- " + desc)
        if ent_lines:
            parts.append(render_prompt('memory/extract/entities', entities='\n'.join(ent_lines)))
    return "\n\n".join(parts)


def _extract_json_array(raw: str) -> list | None:
    text = (raw or "").strip()
    if not text:
        return None
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("["), text.rfind("]")
        if start == -1 or end == -1 or end <= start:
            return None
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, list) else None


def _extract_json_object(raw: str) -> dict | None:
    """从模型输出里抠出一个 JSON 对象；抠不出返回 None。仿 _extract_json_array。"""
    text = (raw or "").strip()
    if not text:
        return None
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def _resolve_entity(entities: dict, subject: str, matched_id: str, identity: str) -> str | None:
    """把 subject 消解到稳定 canonical_id：命中已知实体→追加别名并返回其 id；
    否则建新实体并返回新 id。subject 为空返回 None。就地更新 entities。"""
    subject = (subject or "").strip()
    if not subject:
        return None
    matched_id = (matched_id or "").strip()
    if matched_id and matched_id in entities:
        ent = entities[matched_id]
        if isinstance(ent, dict):
            aliases = ent.setdefault("aliases", [])
            if subject != ent.get("name") and subject not in aliases:
                aliases.append(subject)
            return matched_id
    # 未命中或 id 失效：建新实体
    cid = f"ent_{uuid.uuid4().hex[:12]}"
    entities[cid] = {"name": subject, "aliases": [], "identity": identity}
    return cid


def _parse_extracted_memories(raw: str, turn: int, entities: dict | None = None) -> list[dict]:
    data = _extract_json_array(raw)
    if not data:
        return []
    if entities is None:
        entities = {}
    allowed = {"plot", "character", "item", "location"}
    items: list[dict] = []
    now = time.time()
    for entry in data[:MEMORY_EXTRACT_MAX_ITEMS]:
        if not isinstance(entry, dict):
            continue
        kind = entry.get("type")
        text = (entry.get("text") or "").strip()
        if kind not in allowed or not text:
            continue
        # scope：非法/缺失一律按 event（事件只追加，不会误覆盖其它状态，最安全）
        scope = entry.get("scope")
        if scope not in ("state", "event"):
            scope = "event"
        raw_entities = entry.get("entities") or []
        if not isinstance(raw_entities, list):
            raw_entities = []
        try:
            importance = float(entry.get("importance", 0.5))
        except (TypeError, ValueError):
            importance = 0.5
        importance = max(0.0, min(1.0, importance))
        item = {
            "id": uuid.uuid4().hex,
            "scope": scope,
            "type": kind,
            "text": text,
            "entities": [str(e).strip() for e in raw_entities if str(e).strip()][:12],
            "turn": turn,
            "importance": importance,
            "source": "extractor",
            "ts": now,
        }
        subject = (entry.get("subject") or "").strip()
        if subject:
            item["subject"] = subject
        # 状态型才需要 canonical_id 做覆盖键；事件型只追加，消解可省
        if scope == "state":
            cid = _resolve_entity(entities, subject, entry.get("matched_id", ""), text)
            if cid:
                item["canonical_id"] = cid
        items.append(item)
    return items


# ---- 实时导演：同步规划 / 结构校验 / 异步审计 ----

def _dynamic_director_state(raw: dict | None) -> dict:
    """Normalize old director saves into the dynamic event shape."""
    raw = raw if isinstance(raw, dict) else {}
    if "current_plan" in raw or "event" in raw:
        normalized = dict(raw)
        if isinstance(normalized.get("event"), dict):
            normalized["event"] = dict(normalized["event"])
            normalized["event"].pop("premise", None)
            if not normalized["event"].get("end_condition"):
                normalized["event"]["end_condition"] = (
                    "当前事件 core 中的主要问题得到明确结果，或当前事件确定无法继续"
                )
            if not normalized["event"].get("viewpoint_model"):
                normalized["event"]["viewpoint_model"] = _clean_markdown(
                    normalized["event"].get("cognition_model")
                )
            normalized["event"].pop("cognition_model", None)
        outputs = normalized.get("agent_outputs")
        if isinstance(outputs, dict):
            outputs = dict(outputs)
            if "viewpoint" not in outputs and "cognition" in outputs:
                outputs["viewpoint"] = outputs["cognition"]
            outputs.pop("cognition", None)
            hook_output = outputs.get("hook")
            if isinstance(hook_output, dict) and isinstance(hook_output.get("output"), dict):
                outputs["hook"] = {
                    **hook_output,
                    "output": _hook_text(hook_output["output"]) or {"goal": ""},
                }
            normalized["agent_outputs"] = outputs
        # Old immediate payoff objects used type/outcome/proof and must not be
        # mistaken for the new long-lived desc/trigger contract.
        payoff = normalized.get("payoff_state")
        normalized.setdefault("last_payoff", None)
        normalized_payoff = (
            payoff
            if _is_maintained_payoff(payoff) and _has_reward_binding(payoff)
            else None
        )
        if normalized_payoff and normalized_payoff.get("status") == "triggered":
            normalized["last_payoff"] = normalized_payoff
            normalized_payoff = None
        normalized["payoff_state"] = normalized_payoff
        normalized.setdefault("hook_state", None)
        normalized.setdefault("last_hook", None)
        normalized["hook_state"] = _normalize_hook_state(normalized.get("hook_state"))
        normalized["last_hook"] = _normalize_hook_state(normalized.get("last_hook"))
        normalized.setdefault("agent_outputs", {})
        normalized.setdefault("next_event_seed", None)
        normalized["next_event_stage"] = _normalize_stage(
            normalized.get("next_event_stage")
        )
        normalized.setdefault("event_guidance", None)
        normalized.setdefault("event_history", [])
        normalized.setdefault("character_setting", None)
        normalized["stage"] = _normalize_stage(normalized.get("stage"))
        normalized["stage_generation"] = (
            _clean_text(normalized.get("stage_generation"), 64)
            if normalized["stage"] else ""
        )
        if normalized["stage"] and not normalized["stage_generation"]:
            normalized["stage_generation"] = "legacy-" + hashlib.sha256(
                normalized["stage"]["goal"].encode("utf-8")
            ).hexdigest()[:24]
        normalized["stage_history"] = _normalize_stage_history(
            normalized.get("stage_history")
        )
        if isinstance(normalized.get("story_seed"), dict):
            normalized["story_seed"] = copy.deepcopy(normalized["story_seed"])
        return normalized
    return {
        "event": None,
        "intent": None,
        "current_plan": None,
        "payoff_state": None,
        "last_payoff": None,
        "hook_state": None,
        "last_hook": None,
        "agent_outputs": {},
        "next_event_seed": None,
        "next_event_stage": None,
        "event_guidance": None,
        "event_history": [],
        "character_setting": None,
        "stage": _normalize_stage(raw.get("stage")),
        "stage_generation": "",
        "stage_history": _normalize_stage_history(raw.get("stage_history")),
        "story_seed": copy.deepcopy(raw.get("story_seed")) if isinstance(raw.get("story_seed"), dict) else None,
        "last_audit": None,
        "needs_repair": False,
        "scene": raw.get("scene", ""),
        "scene_turns": int(raw.get("scene_turns") or 0),
        "note": "已从旧导演状态迁移；下一轮按玩家当前行动重新规划。" if raw else "",
    }


STORY_SEED_MARKER = "【STORY_SEED：历史种子证据】"


def _stable_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _normalize_stage(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    goal = _clean_text(value.get("goal"), 240)
    if not goal:
        return None
    try:
        budget = int(value.get("event_budget"))
    except (TypeError, ValueError):
        return None
    budget = max(0, min(6, budget))
    return {"goal": goal, "event_budget": budget}


def _normalize_stage_history(value) -> list[dict]:
    if not isinstance(value, list):
        return []
    history: list[dict] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        goal = _clean_text(item.get("goal"), 240)
        result = _clean_text(item.get("result"), 24)
        if not goal or result not in {"completed", "failed"}:
            continue
        try:
            budget = int(item.get("event_budget"))
        except (TypeError, ValueError):
            budget = 0
        try:
            ended_turn = int(item.get("ended_turn"))
        except (TypeError, ValueError):
            ended_turn = 0
        history.append({
            "goal": goal,
            "event_budget": max(0, min(6, budget)),
            "result": result,
            "ended_turn": max(0, ended_turn),
            "evidence": _clean_text(item.get("evidence"), 360),
        })
    return history


def _is_major_stage_goal(goal: str) -> bool:
    text = _clean_text(goal, 240)
    if len(text) < 4:
        return False
    if any(token in text for token in ("本轮", "下一步", "当前事件")):
        return False
    if text in {"继续调查", "寻找线索", "提升实力", "探索世界", "推进剧情"}:
        return False
    if re.search(
        r"(?:并且|以及|同时|然后|[，,]?并(?:正式|成功|明确|实际)?"
        r"(?:完成|取得|获得|突破|踏入|达到|成为|建立|保住))",
        text,
    ):
        return False
    if any(token in text for token in ("一门功法", "某门功法", "一个宗门", "某个宗门", "某种身份")):
        return False
    return not re.match(
        r"^(?:立刻|马上|去|到|前往|进入|离开|查看|检查|询问|问|攻击|追击|追上|躲避|逃离|翻看|打开|拿|取(?!得))",
        text,
    )


def _stage_realm_target(goal: str) -> str:
    realm = re.search(
        r"(?:突破(?:至|到)?|踏入|迈入|晋入|推进至|提升至)"
        r"(炼气[一二三四五六七八九十\d]+层)(?:$|[，,。！!]|并稳固)",
        goal.strip(),
    )
    return realm[1] if realm else ""


def _stage_goal_key(goal: str, card: dict) -> str:
    goal = re.sub(r"[\s《》「」『』。！!]+", "", goal)
    realm = _stage_realm_target(goal)
    if realm:
        return f"达到{realm}"
    for reward in card["world"]["rewards"]:
        name = re.escape(reward["name"])
        if re.search(
            rf"(?:获得|取得|获取|购得|买到)(?:完整的?)?{name}"
            r"(?:功法实物|完整传授|抄本|全本|功法|实物)?$",
            goal,
        ):
            return f"获得{reward['name']}"
    return re.sub(r"^(?:取得|获取|赢得)", "获得", goal)


def _archived_stage_keys(state: dict) -> set[str]:
    director = _dynamic_director_state(state.get("director_state"))
    card = _card(state)
    return {
        _stage_goal_key(item["goal"], card)
        for item in director.get("stage_history") or []
    }


def _fallback_stage_guidance(state: dict, world_context: dict) -> dict | None:
    archived_goals = _archived_stage_keys(state)
    card = _card(state)
    rewards = world_context.get("reward_candidates") if isinstance(world_context, dict) else []
    arts = str((state.get("character_state") or {}).get("cultivation_arts") or "")
    for row in rewards or []:
        reward = _clean_text(row.get("name"), 100) if isinstance(row, dict) else ""
        if not reward or reward in arts:
            continue
        goal = f"获得《{reward}》"
        if _stage_goal_key(goal, card) not in archived_goals:
            return {"goal": goal, "event_budget": 4}
    card_name = _clean_text(_card(state).get("name"), 80) or "当前世界"
    goal = f"在{card_name}中取得足以长期改变主角处境的身份、能力或重要关系"
    if _stage_goal_key(goal, card) not in archived_goals:
        return {"goal": goal, "event_budget": 4}
    return None


def _stage_guidance_candidate(result: dict | None, state: dict) -> dict | None:
    if not isinstance(result, dict):
        return None
    goal = _clean_text(result.get("goal"), 240)
    if not _is_major_stage_goal(goal) or _stage_goal_key(goal, _card(state)) in _archived_stage_keys(state):
        return None
    try:
        budget = int(result.get("event_budget"))
    except (TypeError, ValueError):
        budget = 4
    return {"goal": goal, "event_budget": max(3, min(6, budget))}


def _stage_for_generation(stage: dict | None) -> dict | None:
    normalized = _normalize_stage(stage)
    if not normalized:
        return None
    return {
        "goal": normalized["goal"],
        # Zero means a prior settlement event failed to settle; every further
        # event remains settlement-due instead of silently opening a new stage.
        "event_budget": max(1, int(normalized.get("event_budget") or 0)),
    }


def _consume_stage_event_budget(stage: dict | None) -> dict | None:
    normalized = _normalize_stage(stage)
    if not normalized:
        return None
    return {
        "goal": normalized["goal"],
        "event_budget": max(0, int(normalized["event_budget"]) - 1),
    }


def _compact_stage_history(history: list[dict]) -> list[dict]:
    history = _normalize_stage_history(history)
    recent_start = len(history) - 6
    compact = []
    for index, item in enumerate(history):
        entry = {key: item[key] for key in ("goal", "result", "ended_turn")}
        if index >= recent_start:
            entry["evidence"] = item["evidence"]
        compact.append(entry)
    return compact


def _story_seed_context(state: dict | None, consumer: str) -> str:
    """Render and verify an immutable full-agent-output seed for one consumer."""
    director = (state or {}).get("director_state")
    seed = director.get("story_seed") if isinstance(director, dict) else None
    if not isinstance(seed, dict):
        return ""
    outputs = seed.get("agent_outputs")
    manifest = seed.get("agent_output_manifest")
    if not isinstance(outputs, dict) or not isinstance(manifest, list):
        raise ValueError("story_seed 缺少 agent_outputs 或哈希清单")
    expected = {str(row.get("name")): row for row in manifest if isinstance(row, dict)}
    if set(expected) != set(outputs):
        raise ValueError("story_seed 中间 Agent 名称与哈希清单不一致")
    for name, value in outputs.items():
        digest = hashlib.sha256(_stable_json(value).encode("utf-8")).hexdigest()
        if expected[name].get("sha256") != digest:
            raise ValueError(f"story_seed Agent 输出哈希不一致: {name}")
    tracked = (state or {}).setdefault("_story_seed_consumed_by", [])
    consumed = seed.setdefault("consumed_by", [])
    for name in tracked:
        if name not in consumed:
            consumed.append(name)
    if consumer not in consumed:
        consumed.append(consumer)
    if consumer not in tracked:
        tracked.append(consumer)
    seed["integrity"] = "verified"
    payload = {
        "source": seed.get("source") or {},
        "agent_output_manifest": manifest,
        "agent_outputs": outputs,
    }
    return render_prompt(
        'shared/story_seed',
        marker=STORY_SEED_MARKER,
        consumer=consumer,
        payload=_stable_json(payload),
    )


def _inject_story_seed_messages(
    messages: list[dict], session_id: str | None, consumer: str
) -> list[dict]:
    state = _CACHE.get(session_id or "")
    context = _story_seed_context(state, consumer)
    if not context:
        return messages
    injected = list(messages)
    injected.insert(1 if injected and injected[0].get("role") == "system" else 0, {
        "role": "system", "content": context,
    })
    return injected


def _preserve_story_seed(state: dict, director: dict) -> dict:
    """Merge turn-local consumption into a director state that may be rebuilt."""
    current = state.get("director_state")
    seed = director.get("story_seed") if isinstance(director.get("story_seed"), dict) else None
    if seed is None and isinstance(current, dict) and isinstance(current.get("story_seed"), dict):
        seed = copy.deepcopy(current["story_seed"])
    if seed is not None:
        consumed = seed.setdefault("consumed_by", [])
        for consumer in state.get("_story_seed_consumed_by", []):
            if consumer not in consumed:
                consumed.append(consumer)
        director["story_seed"] = seed
    return director


def _director_stage_messages(
    state: dict,
    action: str,
    world_context: dict,
    prev: dict,
    memories: list[dict],
) -> list[dict]:
    memory_texts = [
        text
        for item in memories
        if isinstance(item, dict)
        if (text := str(item.get("text") or "").strip())
    ]
    event = prev.get("event") if isinstance(prev.get("event"), dict) else None
    current_plan = prev.get("current_plan") if isinstance(prev.get("current_plan"), dict) else {}
    content = render_prompt(
        "guidance/stage/user",
        character=_stable_json({
            key: value for key, value in (state.get("character_state") or {}).items()
            if key != "updated_at"
        }),
        world=_stable_json(world_context),
        memories=_stable_json(memory_texts),
        recent_story=_story_context(state) or "（暂无）",
        recent_direction=_stable_json({
            "player_action": action,
            "current_event": {
                key: event.get(key)
                for key in ("title", "core", "benefit", "end_condition", "status")
            } if event else None,
            "current_plan": {
                "turn_objective": current_plan.get("turn_objective"),
                "progression_direction": current_plan.get("progression_direction"),
                "event_ended": current_plan.get("event_ended"),
            } if current_plan else None,
            "event_history": prev.get("event_history") or [],
        }),
        stage_history=_stable_json(_compact_stage_history(prev.get("stage_history") or [])),
    )
    return [
        {
            "role": "system",
            "content": render_system_prompt("guidance/stage/system", card=_card(state)),
        },
        {"role": "user", "content": content},
    ]


async def _ensure_stage_guidance(
    state: dict,
    action: str,
    world_context: dict,
    memories: list[dict],
) -> dict:
    director = _dynamic_director_state(state.get("director_state"))
    existing_stage = _normalize_stage(director.get("stage"))
    if existing_stage is not None:
        return director
    messages = _director_stage_messages(state, action, world_context, director, memories)
    result, meta = await _call_director_agent(
        messages,
        "stage_guidance",
        DIRECTOR_STAGE_MAX_TOKENS,
        state.get("session_id"),
    )
    history = director.get("stage_history") or []

    async def verify(candidate: dict | None) -> tuple[dict | None, str]:
        stage = _stage_guidance_candidate(candidate, state)
        if stage is None or not history:
            return stage, ""
        review, _ = await _call_director_agent(
            [
                {"role": "system", "content": render_prompt("guidance/stage/review")},
                messages[1],
                {"role": "user", "content": _stable_json(stage)},
            ],
            "stage_guidance_review", DIRECTOR_STAGE_MAX_TOKENS, state.get("session_id"),
        )
        if review and review.get("repeated") is True:
            archived_goal = _clean_text(review.get("archived_goal"), 240)
            if any(item["goal"] == archived_goal for item in history):
                return None, archived_goal
        return stage, ""

    stage, repeated_goal = await verify(result)
    if result is not None and stage is None:
        feedback = f"该目标与已归档的“{repeated_goal}”重复。" if repeated_goal else ""
        messages.extend([
            {"role": "assistant", "content": _stable_json(result)},
            {"role": "user", "content": (
                f"上一份目标未通过校验。{feedback}按历史和正文重新选一个可达成、未归档的持久结果。"
                "目标只写一个可核实的变化，例如取得具体考较资格。请输出新的 JSON。"
            )},
        ])
        result, meta = await _call_director_agent(
            messages, "stage_guidance", DIRECTOR_STAGE_MAX_TOKENS, state.get("session_id")
        )
        stage, _ = await verify(result)
    latest = _dynamic_director_state(state.get("director_state"))
    # Another background task may have completed or installed a stage while the
    # LLM call was in flight. Never overwrite that newer state with our snapshot.
    if _normalize_stage(latest.get("stage")) is not None:
        return latest
    source = meta["source"] if stage else "fallback"
    fallback_reason = meta.get("fallback_reason", "") if not result else (
        "" if stage else "invalid_stage"
    )
    stage = stage or _fallback_stage_guidance(state, world_context)
    outputs = latest.get("agent_outputs") if isinstance(latest.get("agent_outputs"), dict) else {}
    director = {
        **latest,
        "stage": stage,
        "stage_generation": uuid.uuid4().hex if stage else "",
        "stage_history": _normalize_stage_history(latest.get("stage_history")),
        "agent_outputs": {
            **outputs,
            "stage_guidance": {
                "source": source,
                "model": meta.get("model") if source == "llm" else "local",
                "fallback_reason": fallback_reason,
                "output": stage,
            },
        },
    }
    state["director_state"] = _preserve_story_seed(state, director)
    return state["director_state"]


async def _plan_director_turn(
    state: dict,
    action: str,
    world_context: dict,
    recalled_memories: list[dict] | None = None,
    *,
    event_just_created: bool = False,
) -> dict:
    prev = _dynamic_director_state(state.get("director_state"))
    compact_memories = _compact_memories(recalled_memories or [])

    pacing_result, pacing_meta = await _run_pacing_agent(state, action, prev)
    if pacing_result is None:
        pacing_result = _fallback_director_pacing(prev, action)

    pacing_decision = _sanitize_pacing_decision(pacing_result, prev, action)
    progression_result, progression_meta = await _call_director_agent(
        _director_progression_messages(
            state, action, prev, pacing_decision, compact_memories,
        ),
        "director_progression", DIRECTOR_PROGRESSION_MAX_TOKENS, state.get("session_id"),
    )
    progression_decision = _sanitize_progression_decision(
        progression_result, prev.get("event") or {}
    )
    if event_just_created:
        progression_decision["ended"] = False
    progression_output = dict(progression_decision)

    previous_status = (prev.get("event") or {}).get("status")
    event_action = (
        "resolve" if progression_decision["ended"]
        else "none" if event_just_created
        else "start" if previous_status == "offered"
        else "continue"
    )
    combined_plan = {
        "event_action": event_action,
        "turn_mode": "resolve" if progression_decision["ended"] else "setup" if event_just_created else "progress",
        "route_key": "none",
        "intent": pacing_decision["intent"],
        "intent_resolved": pacing_decision["resolved"],
        "progression_reason": progression_decision["reason"],
        "progression_direction": progression_decision["direction"],
        "event_ended": progression_decision["ended"],
        "stage": "",
        "progress": "",
        "reveal_boundary": "",
        "note": "",
    }

    planned = _apply_director_plan(
        prev,
        combined_plan,
        action,
        world_context,
        state["turns"] + 1,
        memory_candidates=compact_memories,
        advance_scene=False,
        event_just_created=event_just_created,
    )
    planned["payoff_state"] = prev.get("payoff_state")
    planned["last_payoff"] = prev.get("last_payoff")
    planned["current_plan"]["payoff"] = None
    planned["current_plan"]["selected_facts"] = []
    # 事件判定结束后不再抢在玩家开口前预生成下一事件。改由"无事件过渡轮"里，
    # 节奏 Agent 判完玩家新意图后，再以玩家输入+意图为主异步孵化新事件
    # （见 prepare_action 的无事件链路分流与 _schedule_eventless_event_generation）。
    previous_hook = _normalize_hook_state(prev.get("hook_state"))
    if previous_hook and not event_just_created:
        hook_status = (
            "engaged" if planned["current_plan"].get("event_action") == "start"
            else "superseded"
        )
        planned["last_hook"] = {
            **previous_hook,
            "status": hook_status,
            "ended_turn": state["turns"] + 1,
        }
    hook_result, hook_meta = await _call_director_agent(
        _director_hook_messages(
            state, action, planned, previous_hook, world_context, compact_memories
        ),
        "director_hook", DIRECTOR_HOOK_MAX_TOKENS, state.get("session_id"),
    )
    hook_result = _hook_text(hook_result) or {"goal": ""}
    hook_state = None
    if hook_result["goal"]:
        hook_state = {
            **hook_result,
            "id": uuid.uuid4().hex,
            "event_id": (planned.get("event") or {}).get("id"),
            "status": "offered",
            "created_turn": state["turns"] + 1,
        }
    planned["hook_state"] = hook_state
    planned["current_plan"]["hook"] = dict(hook_state) if hook_state else None

    skeleton_result, skeleton_meta = await _call_director_agent(
        _director_skeleton_messages(state, action, planned, compact_memories),
        "director_skeleton",
        DIRECTOR_SKELETON_MAX_TOKENS,
        state.get("session_id"),
    )
    if skeleton_result is None:
        skeleton_result = _fallback_director_skeleton(planned, action)
    action_goal = (hook_state or {}).get("goal", "")
    # 骨架 Agent 不再输出 must_not；禁止项改为纯后端护栏：钩子护栏（此处）+
    # 场景停滞提示（_apply_director_pacing）+ 禁止泄密（_render_director_plan）。
    hook_guard = render_prompt('engine/narrative/plan/hook_guard', action_goal=action_goal)
    skeleton_result = {
        **skeleton_result,
        "action_goal": action_goal,
        "must_not": [hook_guard] if action_goal else [],
    }
    planned = _apply_director_pacing(planned, skeleton_result, prev)
    foundation_outputs = {
        key: value for key, value in (prev.get("agent_outputs") or {}).items()
        if key in {"event", "causal", "viewpoint", "hook", "stage_guidance"}
    }
    metas = {
        **foundation_outputs,
        "progression": {**progression_meta, "output": progression_output},
        "hook": {**hook_meta, "output": hook_result},
        "pacing": {**pacing_meta, "output": pacing_result},
        "director": {**skeleton_meta, "output": skeleton_result},
    }
    fallback_agents = [name for name, meta in metas.items() if meta["source"] == "fallback"]
    planned["planner"] = {
        "source": "fallback" if len(fallback_agents) == len(metas) else "mixed" if fallback_agents else "llm",
        "model": DIRECTOR_LLM_CONFIG.model,
        "fallback_reason": ",".join(fallback_agents),
        "agents": metas,
    }
    planned["agent_outputs"] = dict(metas)
    # 观察层与引导层的结果由后台任务在回合结束后写入，不属于本轮 planner 的
    # agents 列表（它们没有 source 字段，混进 metas 会污染 planner 统计与
    # fallback 判定）。单独补回，使 /api/director 仍能看到最近的观察与引导输出。
    for _key in ("observer", "guidance"):
        _value = (prev.get("agent_outputs") or {}).get(_key)
        if isinstance(_value, dict):
            planned["agent_outputs"][_key] = _value
    current = state.get("director_state") if isinstance(state.get("director_state"), dict) else {}
    planned["story_seed"] = copy.deepcopy(current.get("story_seed") or prev.get("story_seed"))
    _merge_completed_causal(planned, state.get("director_state"))
    return _preserve_story_seed(state, planned)


def _merge_completed_causal(planned: dict, latest_raw: dict | None) -> None:
    """Keep a causal result that completed while the current turn was being planned."""
    latest = _dynamic_director_state(latest_raw)
    planned_event = planned.get("event") if isinstance(planned.get("event"), dict) else None
    latest_event = latest.get("event") if isinstance(latest.get("event"), dict) else None
    if not planned_event or not latest_event or planned_event.get("id") != latest_event.get("id"):
        return
    causal_model = _clean_markdown(latest_event.get("causal_model"))
    if not causal_model:
        return
    planned_event["causal_model"] = causal_model
    latest_causal = (latest.get("agent_outputs") or {}).get("causal")
    if isinstance(latest_causal, dict):
        planned["agent_outputs"]["causal"] = latest_causal
        planned["planner"]["agents"]["causal"] = latest_causal


def _event_requires_new(prev: dict) -> bool:
    event = prev.get("event") if isinstance(prev.get("event"), dict) else None
    return not event or event.get("status") in {"resolved", "abandoned"}


def _event_needs_foundation(prev: dict) -> bool:
    event = prev.get("event") if isinstance(prev.get("event"), dict) else None
    return bool(
        _event_requires_new(prev)
        or not _clean_text((event or {}).get("viewpoint_model"), 12000)
    )


def _director_event_system_prompt(
    world_context: dict,
    memories: list[dict],
    guidance: dict | None = None,
    stage: dict | None = None,
    card: dict | None = None,
) -> str:
    """Place trusted event context after the rules and before the output contract."""
    memory_texts = [
        text
        for item in memories
        if isinstance(item, dict)
        if (text := str(item.get("text") or "").strip())
    ]
    context_parts = [
        render_prompt('shared/stable_world', world=_stable_json(world_context)),
        render_prompt('shared/recent_memories', memories=_stable_json(memory_texts)),
    ]
    stage_snapshot = _stage_for_generation(stage)
    if stage_snapshot:
        context_parts.append(
            render_prompt("engine/event/stage", stage=_stable_json(stage_snapshot))
        )
    if isinstance(guidance, dict) and guidance.get("conflict_seed"):
        context_parts.append(
            render_prompt('engine/event/guidance', guidance=_stable_json(guidance))
        )
    context = "\n\n".join(context_parts)
    return render_system_prompt(
        "engine/event/system", context="\n\n" + context, card=card
    )


def _director_causal_messages(
    event_seed: dict,
    world_context: dict,
    memories: list[dict],
    character: dict,
    recent_story: str,
    card: dict | None = None,
) -> list[dict]:
    memory_texts = [
        text
        for item in memories
        if isinstance(item, dict)
        if (text := str(item.get("text") or "").strip())
    ]
    stable_world = render_prompt('shared/stable_world', world=_stable_json(world_context))
    system_prompt = render_system_prompt(
        "engine/causal/system", context="\n\n" + stable_world, card=card
    )
    user_content = render_prompt(
        'engine/causal/user',
        event=_stable_json(event_seed),
        memories=_stable_json(memory_texts),
        character=_stable_json(character),
        recent_story=recent_story or '（新存档尚无正文）',
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]


async def _ensure_event_foundation(
    state: dict,
    action: str,
    world_context: dict,
    memories: list[dict],
) -> dict:
    prev = _dynamic_director_state(state.get("director_state"))
    existing = prev.get("event") if isinstance(prev.get("event"), dict) else None
    if not _event_needs_foundation(prev):
        if existing and not _clean_markdown(existing.get("causal_model")):
            _schedule_causal_foundation(
                state,
                existing["id"],
                _sanitize_event_creation(existing, world_context),
                world_context,
                memories,
            )
        return prev

    next_seed = prev.get("next_event_seed") if isinstance(prev.get("next_event_seed"), dict) else None
    next_seed_stage = _normalize_stage(prev.get("next_event_stage"))
    reuse_existing = bool(existing and existing.get("status") not in {"resolved", "abandoned"})
    stage_snapshot = None
    if not reuse_existing:
        prev = await _ensure_stage_guidance(state, action, world_context, memories)
        existing = prev.get("event") if isinstance(prev.get("event"), dict) else None
        next_seed = prev.get("next_event_seed") if isinstance(prev.get("next_event_seed"), dict) else None
        next_seed_stage = _normalize_stage(prev.get("next_event_stage"))
        stage_snapshot = _stage_for_generation(prev.get("stage"))
        if next_seed and next_seed_stage != stage_snapshot:
            next_seed = None
            prev["next_event_seed"] = None
            prev["next_event_stage"] = None
    character = {
        key: value for key, value in (state.get("character_state") or {}).items()
        if key != "updated_at"
    }
    base_context = render_prompt(
        'engine/event/user',
        character=_stable_json(character),
        existing_event=_stable_json(
            {
                key: existing.get(key)
                for key in ('title', 'core', 'benefit', 'end_condition', 'status')
            }
            if existing
            else None
        ),
        recent_story=_story_context(state) or '（新存档尚无正文）',
        action=action,
        guidance=_stable_json(prev.get('event_guidance')),
        character_setting=_stable_json(prev.get('character_setting')),
    )

    if next_seed:
        event_result = next_seed
        event_meta = (
            (prev.get("agent_outputs") or {}).get("next_event")
            or {"source": "llm", "model": DIRECTOR_LLM_CONFIG.model, "fallback_reason": ""}
        )
        reuse_existing = False
    elif reuse_existing:
        event_result = {
            "title": existing.get("title") or existing.get("core") or "当前事件",
            "core": existing.get("core") or "当前事件",
            "benefit": existing.get("benefit") or "",
            "end_condition": existing.get("end_condition") or (
                "当前事件 core 中的主要问题得到明确结果，或当前事件确定无法继续"
            ),
        }
        event_meta = {"source": "existing", "model": "stored", "fallback_reason": ""}
    else:
        event_result, event_meta = await _call_director_agent(
            [
                {
                    "role": "system",
                    "content": _director_event_system_prompt(
                        world_context,
                        memories,
                        prev.get("event_guidance"),
                        stage_snapshot,
                        card=_card(state),
                    ),
                },
                {"role": "user", "content": base_context},
            ],
            "director_event",
            DIRECTOR_EVENT_MAX_TOKENS,
            state.get("session_id"),
        )
        if event_result is None:
            event_result = _fallback_event_creation(world_context, stage_snapshot)
    event_seed = _sanitize_event_creation(event_result, world_context, stage_snapshot)

    event_history = [
        item for item in (prev.get("event_history") or [])
        if isinstance(item, dict)
    ]
    if not reuse_existing and existing:
        event_history.append({
            "core": existing.get("core", ""),
            "benefit": existing.get("benefit", ""),
        })
    event_history = event_history[-3:]

    event = {
        **(existing if reuse_existing else {}),
        "id": existing.get("id") if reuse_existing else uuid.uuid4().hex,
        "title": event_seed["title"],
        "core": event_seed["core"],
        "benefit": event_seed["benefit"],
        "end_condition": event_seed["end_condition"],
        "status": existing.get("status") if reuse_existing else "offered",
        "created_turn": (
            int(existing.get("created_turn") or existing.get("start_turn") or state["turns"] + 1)
            if reuse_existing else state["turns"] + 1
        ),
        "turns": int(existing.get("turns") or 0) if reuse_existing else 0,
        # 新事件不能继承已结束事件的幕后因果；每个新 event_id 都必须重新建模。
        "causal_model": (
            _clean_markdown((existing or {}).get("causal_model"))
            if reuse_existing else ""
        ),
        # 视角模型属于单个事件；新事件必须按新 core 和当前位置重新生成。
        "viewpoint_model": (
            _clean_markdown(
                (existing or {}).get("viewpoint_model")
                or (existing or {}).get("cognition_model")
            )
            if reuse_existing else ""
        ),
    }
    if not reuse_existing and stage_snapshot:
        event["stage_snapshot"] = copy.deepcopy(stage_snapshot)
        event["stage_generation"] = _clean_text(prev.get("stage_generation"), 64)
    event.pop("cognition_model", None)
    causal_output = (
        {"source": "existing", "model": "stored", "fallback_reason": "", "output": event["causal_model"]}
        if event["causal_model"] else
        {"source": "pending", "model": DIRECTOR_LLM_CONFIG.model, "fallback_reason": "", "output": None}
    )
    state["director_state"] = {
        **prev,
        "event": event,
        "agent_outputs": {
            "event": {**event_meta, "output": event_result},
            "causal": causal_output,
        },
    }
    if not reuse_existing or not event["causal_model"]:
        _schedule_causal_foundation(
            state, event["id"], event_seed, world_context, memories
        )

    viewpoint_model = event["viewpoint_model"]
    if viewpoint_model:
        viewpoint_meta = {"source": "existing", "model": "stored", "fallback_reason": ""}
    else:
        viewpoint_model, viewpoint_meta = await _call_director_text_agent(
            [
                {
                    "role": "system",
                    "content": render_system_prompt(
                        "engine/viewpoint/system", card=_card(state)
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        render_prompt(
                            "engine/viewpoint/user",
                            core=event_seed["core"],
                            location=_stable_json(world_context.get("location") or {}),
                        )
                    ),
                },
            ],
            "director_viewpoint",
            DIRECTOR_VIEWPOINT_MAX_TOKENS,
            state.get("session_id"),
        )
        if not viewpoint_model:
            viewpoint_model = _fallback_viewpoint_model(event_seed, world_context)

    event["viewpoint_model"] = viewpoint_model

    hook_state = (
        prev.get("hook_state")
        if reuse_existing
        and (prev.get("hook_state") or {}).get("event_id") == event["id"]
        and _is_maintained_hook(prev.get("hook_state"))
        else None
    )
    hook_meta = {"source": "existing", "model": "stored", "fallback_reason": ""}
    hook_result = _hook_text(hook_state) or {"goal": ""}

    latest = _dynamic_director_state(state.get("director_state"))
    latest_event = latest.get("event") if isinstance(latest.get("event"), dict) else None
    if latest_event and latest_event.get("id") == event["id"]:
        completed_causal = _clean_markdown(latest_event.get("causal_model"))
        if completed_causal:
            event["causal_model"] = completed_causal
            causal_output = (latest.get("agent_outputs") or {}).get("causal") or causal_output
    outputs = {
        "event": {**event_meta, "output": event_result},
        "causal": causal_output,
        "viewpoint": {**viewpoint_meta, "output": viewpoint_model},
    }
    for _key in ("observer", "guidance", "stage_guidance"):
        _value = (prev.get("agent_outputs") or {}).get(_key)
        if isinstance(_value, dict):
            outputs[_key] = _value
    if hook_state:
        outputs["hook"] = {**hook_meta, "output": hook_result}
    foundation = {
        **prev,
        "next_event_seed": None,
        "next_event_stage": None,
        "event_guidance": None,
        "event_history": event_history,
        "event": event,
        "intent": None if not reuse_existing else prev.get("intent"),
        "current_plan": None if not reuse_existing else prev.get("current_plan"),
        "hook_state": hook_state,
        "agent_outputs": outputs,
        "needs_repair": False,
    }
    if not reuse_existing:
        foundation["stage"] = _consume_stage_event_budget(stage_snapshot)
    state["director_state"] = _preserve_story_seed(state, foundation)
    return foundation


async def _run_next_event_generation(
    session_id: str,
    context: str,
    world_context: dict | None = None,
    memories: list[dict] | None = None,
) -> None:
    # The observer and the next-event task are both started after a committed
    # turn.  Let the observer finish first so a newly reached no-conflict
    # threshold can install event_guidance before the event Agent is called.
    observer_tasks = [
        task
        for task, info in list(background._TASKS.items())
        if info.get("session_id") == session_id
        and info.get("kind") == "narrative_observer"
        and not task.done()
    ]
    if observer_tasks:
        await asyncio.gather(*observer_tasks, return_exceptions=True)
    state = _CACHE.get(session_id)
    if not state:
        return
    if world_context is None:
        world_context = constraints.director_context(session_id, "")
    if memories is None:
        memories = _compact_memories(_recall_world_memory(state, context))
    director = _dynamic_director_state(state.get("director_state"))
    event = director.get("event") if isinstance(director.get("event"), dict) else None
    if not event or event.get("status") not in {"resolving", "resolved", "abandoned"}:
        return
    director = await _ensure_stage_guidance(state, context, world_context, memories)
    stage_snapshot = _stage_for_generation(director.get("stage"))
    result, meta = await _call_director_agent(
        [
            {
                "role": "system",
                "content": _director_event_system_prompt(
                    world_context,
                    memories,
                    (state.get("director_state") or {}).get("event_guidance"),
                    stage_snapshot,
                    card=_card(state),
                ),
            },
            {"role": "user", "content": context},
        ],
        "director_event",
        DIRECTOR_EVENT_MAX_TOKENS,
        session_id,
    )
    if result is None:
        return
    state = _CACHE.get(session_id)
    if not state:
        return
    director = _dynamic_director_state(state.get("director_state"))
    event = director.get("event") if isinstance(director.get("event"), dict) else None
    if not event or event.get("status") not in {"resolving", "resolved", "abandoned"}:
        return
    world_context = constraints.director_context(session_id, "")
    seed = _sanitize_event_creation(result, world_context, stage_snapshot)
    current_stage = _stage_for_generation(director.get("stage"))
    if current_stage != stage_snapshot:
        return
    director["next_event_seed"] = seed
    director["next_event_stage"] = copy.deepcopy(stage_snapshot)
    outputs = director.get("agent_outputs") if isinstance(director.get("agent_outputs"), dict) else {}
    director["agent_outputs"] = {
        **outputs,
        "next_event": {**meta, "output": seed},
    }
    state["director_state"] = director
    store.save_director_state(session_id, director)


def _schedule_eventless_event_generation(
    state: dict,
    action: str,
    intent: dict,
) -> None:
    """无事件过渡轮：节奏 Agent 判完玩家意图后，以玩家输入+意图为主异步孵化新事件。

    以玩家当前输入和刚判出的意图为方向主体，旧事件仅作已结束的背景，避免续写刚结束
    的冲突。落盘链路（写 next_event_seed）复用 _run_next_event_generation。
    """
    session_id = state.get("session_id")
    if not session_id:
        return
    current = _NEXT_EVENT_TASKS.get(session_id)
    if current and not current.done():
        return
    world_context = constraints.director_context(session_id, action)
    recall_query = "\n\n".join(
        part for part in (action, _story_context(state)) if part
    )
    memories = _compact_memories(_recall_world_memory(state, recall_query))
    context = _eventless_event_generation_context(state, action, intent)
    task = background.track(
        asyncio.create_task(
            _run_next_event_generation(session_id, context, world_context, memories)
        ),
        session_id,
        "director_next_event",
    )
    _NEXT_EVENT_TASKS[session_id] = task
    task.add_done_callback(
        lambda done, key=session_id: _NEXT_EVENT_TASKS.pop(key, None)
        if _NEXT_EVENT_TASKS.get(key) is done else None
    )


def _eventless_event_generation_context(state: dict, action: str, intent: dict) -> str:
    event = (state.get("director_state") or {}).get("event") or {}
    character = {
        key: value for key, value in (state.get("character_state") or {}).items()
        if key != "updated_at"
    }
    return render_prompt(
        'engine/event/next_user',
        action=action or '',
        intent=_stable_json(intent or {}),
        recent_story=_story_context(state) or '（新存档尚无正文）',
        ended_event=_stable_json(
            {key: event.get(key) for key in ('title', 'core', 'benefit', 'end_condition')}
        ),
        character=_stable_json(character),
    )


def _schedule_causal_foundation(
    state: dict,
    event_id: str,
    event_seed: dict,
    world_context: dict,
    memories: list[dict],
) -> None:
    current = _CAUSAL_TASKS.get(event_id)
    if current and not current.done():
        return
    character = {
        key: value for key, value in (state.get("character_state") or {}).items()
        if key != "updated_at"
    }
    recent_story = _story_context(state)
    task = background.track(
        asyncio.create_task(
            _run_causal_foundation(
                state.get("session_id"),
                event_id,
                event_seed,
                world_context,
                memories,
                character,
                recent_story,
                int(state.get("turns") or 0) + 1,
            )
        ),
        state.get("session_id"),
        "director_causal",
    )
    _CAUSAL_TASKS[event_id] = task
    task.add_done_callback(lambda done, key=event_id: (
        _CAUSAL_TASKS.pop(key, None) if _CAUSAL_TASKS.get(key) is done else None
    ))


async def _run_causal_foundation(
    session_id: str,
    event_id: str,
    event_seed: dict,
    world_context: dict,
    memories: list[dict],
    character: dict,
    recent_story: str,
    turn: int,
) -> None:
    source = "llm"
    model = DIRECTOR_LLM_CONFIG.model
    reason = ""
    try:
        messages = _inject_story_seed_messages(
            _director_causal_messages(
                event_seed,
                world_context,
                memories,
                character,
                recent_story,
                card=_card(_CACHE.get(session_id)),
            ),
            session_id,
            "director_causal",
        )
        raw = await complete_chat(
            messages,
            temperature=0.2,
            max_tokens=DIRECTOR_CAUSAL_MAX_TOKENS,
            config=DIRECTOR_CAUSAL_LLM_CONFIG,
            request_type="director_causal",
            session_id=session_id,
            turn=turn,
        )
        causal_model = _clean_markdown(raw)
        if not causal_model:
            raise ValueError("empty_markdown")
    except Exception as exc:  # noqa: BLE001
        source = "fallback"
        model = "local"
        reason = "empty_markdown" if str(exc) == "empty_markdown" else type(exc).__name__
        causal_model = _fallback_causal_model(event_seed, world_context)
        _LOG.exception("director_causal failed asynchronously for event %s", event_id)

    state = _CACHE.get(session_id)
    if not state:
        return
    director = _dynamic_director_state(state.get("director_state"))
    event = director.get("event") if isinstance(director.get("event"), dict) else None
    if not event or event.get("id") != event_id:
        return
    event["causal_model"] = causal_model
    director["event"] = event
    outputs = director.get("agent_outputs") if isinstance(director.get("agent_outputs"), dict) else {}
    director["agent_outputs"] = {
        **outputs,
        "causal": {
            "source": source,
            "model": model,
            "fallback_reason": reason,
            "output": causal_model,
        },
    }
    state["director_state"] = director
    store.save_director_state(session_id, director)


async def _call_director_agent(
    messages: list[dict], request_type: str, max_tokens: int, session_id: str | None
) -> tuple[dict | None, dict]:
    messages = _inject_story_seed_messages(messages, session_id, request_type)
    state = _CACHE.get(session_id) if session_id else None
    trace_turn = int((state or {}).get("turns") or 0) + 1
    result = None
    reason = ""
    attempts = 0
    for attempt in range(1, 4):
        attempts = attempt
        try:
            raw = await asyncio.wait_for(
                complete_chat(
                    messages,
                    temperature=0.25,
                    max_tokens=max_tokens,
                    config=DIRECTOR_LLM_CONFIG,
                    request_type=request_type,
                    session_id=session_id,
                    turn=trace_turn,
                ),
                timeout=DIRECTOR_PLANNER_TIMEOUT_SECONDS,
            )
            result = _extract_json_object(raw)
            if result is not None:
                break
            reason = "invalid_json"
        except asyncio.TimeoutError:
            reason = "timeout"
        except Exception as exc:  # noqa: BLE001
            reason = type(exc).__name__
        if attempt < 3:
            await asyncio.sleep(2 ** (attempt - 1))
    if result is None:
        _LOG.warning(
            "%s exhausted %s attempts (%s); using fallback",
            request_type,
            attempts,
            reason,
        )
    return result, {
        "source": "llm" if result is not None else "fallback",
        "model": DIRECTOR_LLM_CONFIG.model if result is not None else "local",
        "fallback_reason": reason,
        "attempts": attempts,
    }


async def _call_director_text_agent(
    messages: list[dict],
    request_type: str,
    max_tokens: int,
    session_id: str | None,
) -> tuple[str | None, dict]:
    messages = _inject_story_seed_messages(messages, session_id, request_type)
    state = _CACHE.get(session_id) if session_id else None
    trace_turn = int((state or {}).get("turns") or 0) + 1
    result = None
    reason = ""
    try:
        raw = await asyncio.wait_for(
            complete_chat(
                messages,
                temperature=0.2,
                max_tokens=max_tokens,
                config=DIRECTOR_LLM_CONFIG,
                request_type=request_type,
                session_id=session_id,
                turn=trace_turn,
            ),
            timeout=DIRECTOR_PLANNER_TIMEOUT_SECONDS,
        )
        result = _clean_markdown(raw)
        if not result:
            reason = "empty_markdown"
            result = None
    except asyncio.TimeoutError:
        reason = "timeout"
        _LOG.warning("%s timed out after %ss; using fallback", request_type, DIRECTOR_PLANNER_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        reason = type(exc).__name__
        _LOG.exception("%s failed", request_type)
    return result, {
        "source": "llm" if result is not None else "fallback",
        "model": DIRECTOR_LLM_CONFIG.model if result is not None else "local",
        "fallback_reason": reason,
    }


def _memory_search_tool_keywords(result: dict) -> list[str] | None:
    if result.get("tool") != "search_memory":
        return None
    arguments = result.get("arguments") if isinstance(result.get("arguments"), dict) else {}
    keywords = arguments.get("keywords") or []
    if isinstance(keywords, str):
        keywords = [keywords]
    if not isinstance(keywords, list):
        return []
    return [str(keyword).strip() for keyword in keywords if str(keyword).strip()][:6]


async def _run_pacing_agent(
    state: dict, action: str, prev: dict
) -> tuple[dict | None, dict]:
    """Run the pacing Agent through a bounded search-memory ReAct loop."""
    messages = _director_pacing_messages(state, action, prev)
    if agemem.enabled(state):
        system = messages[0]["content"]
        start, end = system.index("# 记忆搜索工具（ReAct）"), system.index("# 最终输出")
        messages[0]["content"] = system[:start] + system[end:]
        messages[1]["content"] += "\n\n" + _world_memory_dossier(state.get("memory_selection", []))
        return await _call_director_agent(messages, "director_pacing", DIRECTOR_PACING_MAX_TOKENS, state.get("session_id"))
    tool_calls: list[dict] = []
    for _step in range(PACING_REACT_MAX_TOOL_CALLS + 1):
        result, meta = await _call_director_agent(
            messages,
            "director_pacing",
            DIRECTOR_PACING_MAX_TOKENS,
            state.get("session_id"),
        )
        if result is None:
            return None, {**meta, "tool_calls": tool_calls}
        keywords = _memory_search_tool_keywords(result)
        if keywords is None:
            return result, {**meta, "tool_calls": tool_calls}
        if len(tool_calls) >= PACING_REACT_MAX_TOOL_CALLS:
            return None, {
                "source": "fallback",
                "model": "local",
                "fallback_reason": "tool_limit",
                "tool_calls": tool_calls,
            }
        texts = _search_world_memory_by_keywords(state, keywords)
        observation = {
            "tool": "search_memory",
            "keywords": keywords,
            "results": texts,
        }
        tool_calls.append(observation)
        messages.extend(
            [
                {"role": "assistant", "content": _stable_json(result)},
                {
                    "role": "user",
                    "content": (
                        render_prompt(
                            'engine/pacing/tool_result', observation=_stable_json(observation)
                        )
                    ),
                },
            ]
        )
    return None, {
        "source": "fallback",
        "model": "local",
        "fallback_reason": "tool_limit",
        "tool_calls": tool_calls,
    }


def _compact_director_state(prev: dict) -> dict:
    event = prev.get("event") if isinstance(prev.get("event"), dict) else None
    plan = prev.get("current_plan") if isinstance(prev.get("current_plan"), dict) else {}
    audit = prev.get("last_audit") if isinstance(prev.get("last_audit"), dict) else {}
    return {
        "event": ({
            "id": event.get("id"),
            "core": event.get("core"),
            "benefit": event.get("benefit"),
            "end_condition": event.get("end_condition"),
            "start_turn": event.get("start_turn"),
            "status": event.get("status"),
            "turns": event.get("turns"),
        } if event else None),
        "stage": _normalize_stage(prev.get("stage")),
        "intent": prev.get("intent"),
        "previous_hook": _hook_text(prev.get("hook_state")),
        "previous_result": {
            "turn_objective": plan.get("turn_objective") or plan.get("current_goal"),
            "intent_resolved": plan.get("intent_resolved"),
            "event_ended": plan.get("event_ended"),
            "audit": {
                "fulfilled": audit.get("fulfilled"),
                "payoff_triggered": audit.get("payoff_triggered"),
                "note": audit.get("note"),
            } if audit else None,
        },
        "scene": prev.get("scene"),
        "scene_turns": prev.get("scene_turns", 0),
        "needs_repair": bool(prev.get("needs_repair")),
    }


def _director_payoff_messages(
    state: dict,
    action: str,
    world_context: dict,
    prev: dict,
    memories: list[dict],
) -> list[dict]:
    character = {
        key: value for key, value in (state.get("character_state") or {}).items()
        if key != "updated_at"
    }
    memory_texts = [
        text
        for memory in memories
        if isinstance(memory, dict)
        and isinstance((text := memory.get("text")), str)
        and (text := text.strip())
    ]
    world_layer = {
        "world_version": 1,
        "world_slice": world_context,
        "protagonist_memories": memory_texts,
    }
    payoff_content = render_prompt(
        'engine/payoff/user',
        turn=state['turns'] + 1,
        payoff=_stable_json(prev.get('payoff_state')),
        character=_stable_json(character),
        recent_story=_story_context(state) or '（暂无）',
        action=action,
    )
    return [
        {
            "role": "system",
            "content": render_system_prompt("engine/payoff/system", card=_card(state)),
        },
        {
            "role": "system",
            "content": render_prompt(
                "engine/payoff/world", world=_stable_json(world_layer)
            ),
        },
        {"role": "user", "content": payoff_content},
    ]


def _director_payoff_retry_messages(
    state: dict,
    action: str,
    world_context: dict,
    prev: dict,
    memories: list[dict],
    failed_result: dict,
) -> list[dict]:
    """Ask the payoff agent to repair an output rejected by the world binder."""
    messages = _director_payoff_messages(state, action, world_context, prev, memories)
    opportunity_names = [
        str(row.get("name", "")).strip()
        for row in world_context.get("opportunities", [])
        if str(row.get("name", "")).strip()
    ]
    reward_names = [
        str(row.get("name", "")).strip()
        for row in world_context.get("reward_candidates", [])
        if str(row.get("name", "")).strip()
    ]
    feedback = {
        "failed_output": failed_result,
        "failure": render_prompt('engine/payoff/retry_failure'),
        "required": render_prompt('engine/payoff/retry_requirements'),
        "standard_opportunity_names": opportunity_names,
        "standard_reward_names": reward_names,
    }
    messages.append(
        {
            "role": "user",
            "content": render_prompt('engine/payoff/retry', feedback=_stable_json(feedback)),
        }
    )
    return messages


def _director_pacing_messages(
    state: dict,
    action: str,
    prev: dict,
) -> list[dict]:
    event = prev.get("event") or {}
    complete_event = {
        key: value for key, value in event.items()
        if key not in {"viewpoint_model", "cognition_model"}
    }
    content = render_prompt(
        'engine/pacing/user',
        event=_stable_json(complete_event),
        recent_story=_story_context(state, latest=True) or '（暂无）',
        action=action,
    )
    return [
        {
            "role": "system",
            "content": render_system_prompt("engine/pacing/system", card=_card(state)),
        },
        {"role": "user", "content": content},
    ]


def _director_progression_messages(
    state: dict,
    action: str,
    prev: dict,
    pacing: dict,
    memories: list[dict],
) -> list[dict]:
    event = prev.get("event") or {}
    memory_texts = [
        text
        for item in memories
        if isinstance(item, dict)
        if (text := str(item.get("text") or "").strip())
    ]
    content = render_prompt(
        'engine/progression/user',
        event=_stable_json(
            {
                key: event.get(key)
                for key in (
                    'id',
                    'title',
                    'core',
                    'benefit',
                    'end_condition',
                    'status',
                    'turns',
                    'created_turn',
                )
            }
        ),
        causal_model=_clean_markdown(event.get('causal_model')),
        viewpoint_model=_clean_markdown(event.get('viewpoint_model')),
        memories=_stable_json(memory_texts),
        pacing=_stable_json(pacing),
        previous_state=_stable_json(_compact_director_state(prev)),
        recent_story=_story_context(state) or '（暂无）',
        action=action,
    )
    return [
        {
            "role": "system",
            "content": render_system_prompt(
                "engine/progression/system", card=_card(state)
            ),
        },
        {"role": "user", "content": content},
    ]


def _director_hook_messages(
    state: dict,
    action: str,
    planned: dict,
    previous_hook: dict | None,
    world_context: dict,
    memories: list[dict],
) -> list[dict]:
    event = planned.get("event") or {}
    plan = planned.get("current_plan") or {}
    memory_texts = [
        text
        for item in memories
        if isinstance(item, dict)
        if (text := str(item.get("text") or "").strip())
    ]
    content = render_prompt(
        'engine/hook/user',
        event=_stable_json(
            {
                key: event.get(key)
                for key in ('id', 'title', 'core', 'benefit', 'end_condition', 'status', 'turns')
            }
        ),
        causal_model=_clean_markdown(event.get('causal_model')),
        viewpoint_model=_clean_markdown(event.get('viewpoint_model')),
        memories=_stable_json(memory_texts),
        location=_stable_json(world_context.get('location') or {}),
        previous_hook=_stable_json(_hook_text(previous_hook)),
        intent=_stable_json(
            {'intent': plan.get('intent'), 'resolved': plan.get('intent_resolved')}
        ),
        progression=_stable_json(
            {
                'reason': plan.get('progression_reason'),
                'direction': plan.get('progression_direction'),
                'ended': plan.get('event_ended'),
            }
        ),
        recent_story=_story_context(state) or '（暂无）',
        action=action,
    )
    return [
        {
            "role": "system",
            "content": render_system_prompt("engine/hook/system", card=_card(state)),
        },
        {"role": "user", "content": content},
    ]


def _director_skeleton_messages(
    state: dict, action: str, planned: dict, memories: list[dict]
) -> list[dict]:
    event = planned.get("event") or {}
    plan = planned.get("current_plan") or {}
    memory_texts = [
        text
        for item in memories
        if isinstance(item, dict)
        if (text := str(item.get("text") or "").strip())
    ]
    content = render_prompt(
        'engine/skeleton/user',
        event=_stable_json(
            {
                key: event.get(key)
                for key in ('id', 'title', 'core', 'benefit', 'end_condition', 'status', 'turns')
            }
        ),
        causal_model=_clean_markdown(event.get('causal_model')),
        viewpoint_model=_clean_markdown(event.get('viewpoint_model')),
        memories=_stable_json(memory_texts),
        pacing=_stable_json(
            {
                'intent': plan.get('intent'),
                'resolved': plan.get('intent_resolved'),
                'forced_reasons': plan.get('forced_reasons'),
            }
        ),
        progression=_stable_json(
            {
                'reason': plan.get('progression_reason'),
                'direction': plan.get('progression_direction'),
                'ended': plan.get('event_ended'),
            }
        ),
        hook=_stable_json(plan.get('hook')),
        recent_story=_story_context(state) or '（暂无）',
        action=action,
    )
    return [
        {
            "role": "system",
            "content": render_system_prompt(
                "engine/skeleton/system", card=_card(state)
            ),
        },
        {"role": "user", "content": content},
    ]


def _fallback_event_creation(world_context: dict, stage: dict | None = None) -> dict:
    location = (world_context.get("location") or {}).get("location_name") or "当前地点"
    stage_snapshot = _stage_for_generation(stage)
    if stage_snapshot:
        goal = stage_snapshot["goal"]
        if int(stage_snapshot.get("event_budget") or 0) <= 1:
            return {
                "title": f"{location}阶段收束",
                "core": f"{location}出现可利用当前已知条件推动“{goal}”的机会",
                "benefit": f"沿既有进展实际推动“{goal}”",
                "end_condition": f"正文明确实现“{goal}”，或正文证明该目标已无任何可行途径",
            }
        return {
            "title": f"{location}阶段推进",
            "core": f"{location}出现一项会实质推进长期目标“{goal}”的现实变化",
            "benefit": f"获得推进“{goal}”所需的关键进展、关系或信息",
            "end_condition": f"本事件对“{goal}”产生可验证进展，或该推进路线被明确否定",
        }
    return {
        "title": f"{location}当前事件",
        "core": f"{location}正在出现一项玩家角色可以观察和介入的现实变化",
        "benefit": f"通过介入{location}的变化获得可以确认的新信息",
        "end_condition": f"{location}的当前变化得到明确结果或确定无法继续",
    }


def _fallback_director_pacing(prev: dict, action: str) -> dict:
    previous_key = _clean_text((prev.get("intent") or {}).get("key"), 120)
    key = _clean_text(action, 120) or "尚未行动"
    same = bool(previous_key and "".join(previous_key.split()) == "".join(key.split()))
    return {
        "intent": {"key": key, "same_as_previous": same},
        "resolved": True,
    }


def _sanitize_pacing_decision(result: dict | None, prev: dict, action: str) -> dict:
    fallback = _fallback_director_pacing(prev, action)
    if not isinstance(result, dict):
        return fallback
    intent = result.get("intent") if isinstance(result.get("intent"), dict) else {}
    return {
        "intent": {
            "key": _clean_text(intent.get("key"), 120) or fallback["intent"]["key"],
            "same_as_previous": bool(intent.get("same_as_previous")),
        },
        "resolved": bool(result.get("resolved")),
    }


def _sanitize_progression_decision(result: dict | None, event: dict) -> dict:
    fallback_reason = render_prompt('engine/progression/fallback_reason')
    fallback_direction = render_prompt(
        'engine/progression/fallback_direction',
        core=_clean_text(event.get('core'), 160) or '当前事件',
        benefit=_clean_text(event.get('benefit'), 120) or '事件可获好处',
    )
    if not isinstance(result, dict):
        return {"reason": fallback_reason, "direction": fallback_direction, "ended": False}
    return {
        "reason": _clean_text(result.get("reason"), 360) or fallback_reason,
        "direction": _clean_text(result.get("direction"), 360) or fallback_direction,
        "ended": bool(result.get("ended")),
    }


def _fallback_director_payoff(prev: dict) -> dict:
    """Preserve an existing payoff when the payoff Agent is unavailable."""
    payoff = prev.get("payoff_state") if _is_maintained_payoff(prev.get("payoff_state")) else {}
    return {"desc": payoff.get("desc", ""), "trigger": payoff.get("trigger", "")}


def _fallback_director_skeleton(planned: dict, action: str) -> dict:
    return {
        "turn_objective": f"让玩家行动产生明确进展：{action[:80]}",
        "beats": ["直接落实玩家行动", "给出可以验证的结果或代价"],
        "action_goal": _clean_text(
            ((planned.get("current_plan") or {}).get("hook") or {}).get("goal"), 240
        ),
        "scene": planned.get("scene") or "",
        "scene_change": False,
        "note": "导演 Agent不可用，已采用本地紧凑骨架。",
    }


def _clean_text(value, limit: int = 240) -> str:
    return str(value or "").strip()[:limit]


def _clean_markdown(value, limit: int = 12000) -> str:
    text = str(value or "").strip()
    if text.startswith("```") and text.endswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1]).strip()
    return text[:limit]


def _sanitize_event_creation(
    result: dict,
    world_context: dict,
    stage: dict | None = None,
) -> dict:
    result = result if isinstance(result, dict) else {}
    fallback = _fallback_event_creation(world_context, stage)
    sanitized = {
        "title": _clean_text(result.get("title"), 100) or fallback["title"],
        "core": _clean_text(result.get("core"), 300) or fallback["core"],
        "benefit": _clean_text(result.get("benefit"), 240) or fallback["benefit"],
        "end_condition": (
            _clean_text(result.get("end_condition"), 300) or fallback["end_condition"]
        ),
    }
    stage_snapshot = _stage_for_generation(stage)
    if stage_snapshot and stage_snapshot["event_budget"] <= 1:
        goal = stage_snapshot["goal"]
        sanitized["end_condition"] = _clean_text(
            f"正文明确实现“{goal}”，或正文证明该目标已无任何可行途径",
            300,
        )
    return sanitized


def _fallback_causal_model(event_seed: dict, world_context: dict) -> str:
    location = (world_context.get("location") or {}).get("location_name") or "当前地点"
    return render_prompt(
        'engine/causal/fallback',
        title=event_seed['title'],
        location=location,
        core=event_seed['core'],
        benefit=event_seed.get('benefit') or '确认事件信息',
    )


def _fallback_viewpoint_model(event_seed: dict, world_context: dict) -> str:
    location = (world_context.get("location") or {}).get("location_name") or "当前地点"
    site = (world_context.get("location") or {}).get("site_name")
    position = f"{location}的{site}" if site else location
    return render_prompt('engine/viewpoint/fallback', title=event_seed['title'], position=position)


def _fallback_hook_creation(event_seed: dict, world_context: dict) -> dict:
    location = (world_context.get("location") or {}).get("location_name") or "当前地点"
    return {"goal": f"留意{location}的变化并确认发生了什么"}


def _clean_string_list(value, *, limit: int = 6, item_limit: int = 180) -> list[str]:
    if not isinstance(value, list):
        return []
    return [_clean_text(item, item_limit) for item in value[:limit] if _clean_text(item, item_limit)]


def _is_maintained_payoff(value) -> bool:
    return bool(
        isinstance(value, dict)
        and _clean_text(value.get("desc"), 360)
        and _clean_text(value.get("trigger"), 360)
    )


def _is_maintained_hook(value) -> bool:
    return bool(
        isinstance(value, dict)
        and _clean_text(value.get("goal"), 240)
    )


def _hook_text(value: dict | None) -> dict | None:
    if not _is_maintained_hook(value):
        return None
    return {"goal": _clean_text(value.get("goal"), 240)}


def _normalize_hook_state(value: dict | None) -> dict | None:
    text = _hook_text(value)
    if text is None:
        return None
    normalized = {**value, **text}
    normalized.pop("desc", None)
    return normalized


def _reconcile_hook_state(
    prev: dict,
    result: dict,
    engaged: bool,
    turn: int,
) -> tuple[dict | None, dict | None]:
    previous = _normalize_hook_state(prev.get("hook_state"))
    candidate = _hook_text(result)
    last_hook = prev.get("last_hook") if isinstance(prev.get("last_hook"), dict) else None

    if previous and engaged:
        return None, {
            **previous,
            "status": "engaged",
            "engaged_turn": turn,
        }
    if previous:
        same = candidate and candidate["goal"] == previous.get("goal")
        if same or candidate is None:
            return previous, last_hook
        age = turn - int(previous.get("created_turn") or turn)
        if age < 3:
            return previous, last_hook
        last_hook = {
            **previous,
            "status": "expired",
            "ended_turn": turn,
        }
    if candidate is None:
        return None, last_hook
    return {
        **candidate,
        "id": uuid.uuid4().hex,
        "status": "offered",
        "created_turn": turn,
    }, last_hook


def _has_payoff_binding(value) -> bool:
    binding = value.get("binding") if isinstance(value, dict) else None
    return bool(
        isinstance(binding, dict)
        and _clean_text(binding.get("opportunity_id"), 120)
        and _clean_text(binding.get("reward_id"), 120)
        and bool(_clean_text(binding.get("reward_kind"), 80))
    )


def _has_reward_binding(value) -> bool:
    binding = value.get("binding") if isinstance(value, dict) else None
    return bool(
        isinstance(binding, dict)
        and _clean_text(binding.get("reward_id"), 120)
        and bool(_clean_text(binding.get("reward_kind"), 80))
    )


def _payoff_text(value: dict | None) -> dict | None:
    if not _is_maintained_payoff(value):
        return None
    return {
        "desc": _clean_text(value.get("desc"), 360),
        "trigger": _clean_text(value.get("trigger"), 360),
    }


def _resolve_payoff_binding(result: dict, world_context: dict) -> dict | None:
    candidate = _payoff_text(result)
    if candidate is None:
        return None
    desc = candidate["desc"]
    opportunities = [
        row for row in world_context.get("opportunities", [])
        if _clean_text(row.get("name"), 120) in desc
    ]
    rewards = [
        row for row in world_context.get("reward_candidates", [])
        if _clean_text(row.get("name"), 120) in desc
    ]
    if not rewards:
        return None
    # Descriptions often mention an existing item before the newly acquired
    # reward (for example, trading 引气诀 for 铁骨功). Treat the last standard
    # reward name as the acquired result instead of rejecting the payoff as
    # ambiguous.
    reward = max(rewards, key=lambda row: _reward_match_score(desc, row))
    binding = {
        "reward_kind": reward.get("reward_kind") or "art",
        "reward_id": str(reward["id"]),
        "reward_name": _clean_text(reward["name"], 120),
    }
    if opportunities:
        opportunity = max(
            opportunities,
            key=lambda row: desc.rfind(_clean_text(row.get("name"), 120)),
        )
        if any(
            row.get("opportunity_id") == opportunity["id"]
            for row in world_context.get("existing_reward_bindings", [])
        ):
            return None
        binding.update({
            "opportunity_id": str(opportunity["id"]),
            "opportunity_name": _clean_text(opportunity["name"], 120),
        })
    return binding


def _reward_match_score(desc: str, row: dict) -> tuple[int, int]:
    """Prefer a standard reward named immediately after an acquisition verb."""
    name = _clean_text(row.get("name"), 120)
    index = desc.rfind(name)
    if index < 0:
        return (0, -1)
    prefix = desc[max(0, index - 10):index]
    acquisition = 1 if re.search(r"(?:获得|得到|换取|取得|拿到|获取|学会|习得)[「『\"“]?$", prefix) else 0
    return (acquisition, index)


def _reconcile_payoff_state(
    prev: dict,
    result: dict,
    turn: int,
    world_context: dict | None = None,
) -> tuple[dict | None, dict | None]:
    previous = prev.get("payoff_state") if _is_maintained_payoff(prev.get("payoff_state")) else None
    candidate = _payoff_text(result)
    binding = _resolve_payoff_binding(result, world_context) if world_context is not None else None
    last_payoff = prev.get("last_payoff") if isinstance(prev.get("last_payoff"), dict) else None

    if previous and previous.get("status", "pending") == "pending":
        same = candidate and all(candidate[key] == previous.get(key) for key in ("desc", "trigger"))
        if same or candidate is None:
            return previous, last_payoff
        if world_context is not None and binding is None:
            return previous, last_payoff
        last_payoff = {
            **previous,
            "status": "triggered",
            "triggered_turn": max(0, turn - 1),
            "trigger_source": "payoff_agent_recent_story",
        }
    elif previous and previous.get("status") == "triggered":
        last_payoff = previous
        same = candidate and all(candidate[key] == previous.get(key) for key in ("desc", "trigger"))
        if same or candidate is None:
            return None, last_payoff

    if candidate is None or (world_context is not None and binding is None):
        return None, last_payoff
    payoff = {
        **candidate,
        "id": uuid.uuid4().hex,
        "status": "pending",
        "created_turn": turn,
    }
    if binding is not None:
        payoff["binding"] = binding
    return payoff, last_payoff


def _payoff_selected_facts(payoff: dict | None, world_context: dict) -> list[dict]:
    """Expose only the opportunity and reward selected by the dynamic binding."""
    if not _is_maintained_payoff(payoff):
        return []
    binding = payoff.get("binding") if isinstance(payoff, dict) else {}
    reference_ids = [binding.get("opportunity_id"), binding.get("reward_id")]
    return constraints.selected_director_facts(world_context, reference_ids)


def _sanitize_director_plan(
    result: dict,
    world_context: dict,
    memory_ids: set[str] | None = None,
) -> dict:
    route_key = result.get("route_key") if result.get("route_key") in DIRECTOR_ROUTE_KEYS else "other"
    action = result.get("event_action")
    mode = result.get("turn_mode")
    intent = result.get("intent") if isinstance(result.get("intent"), dict) else {}
    return {
        "event_action": action if action in DIRECTOR_EVENT_ACTIONS else "none",
        "turn_mode": mode if mode in DIRECTOR_TURN_MODES else "progress",
        "route_key": route_key,
        "intent": {
            "key": _clean_text(intent.get("key"), 120),
            "same_as_previous": bool(intent.get("same_as_previous")),
        },
        "intent_resolved": bool(result.get("intent_resolved")),
        "progression_reason": _clean_text(result.get("progression_reason"), 360),
        "progression_direction": _clean_text(result.get("progression_direction"), 360),
        "event_ended": bool(result.get("event_ended")),
        "stage": _clean_text(result.get("stage"), 180),
        "progress": _clean_text(result.get("progress"), 360),
        "reveal_boundary": _clean_text(result.get("reveal_boundary"), 360),
        "payoff": None,
        "turn_objective": "",
        "beats": [],
        "action_goal": "",
        "must_not": [],
        "scene": "",
        "scene_change": False,
        "note": "",
    }


def _sanitize_pacing_result(result: dict, allow_reward_state: bool = False) -> dict:
    return {
        "turn_objective": _clean_text(
            result.get("turn_objective") or result.get("current_goal"), 280
        ),
        "beats": _clean_string_list(result.get("beats"), limit=3, item_limit=120),
        "action_goal": _clean_text(result.get("action_goal"), 240),
        "must_not": _clean_string_list(result.get("must_not"), limit=6),
        "scene": _clean_text(result.get("scene"), 100),
        "scene_change": bool(result.get("scene_change")),
        "note": _clean_text(result.get("note"), 300),
    }


def _same_intent(prev_intent: dict | None, plan_intent: dict) -> bool:
    if not isinstance(prev_intent, dict):
        return False
    old = "".join((prev_intent.get("key") or "").split())
    new = "".join((plan_intent.get("key") or "").split())
    return bool(plan_intent.get("same_as_previous") or (old and new and old == new))


def _apply_director_plan(
    prev: dict,
    result: dict,
    action: str,
    world_context: dict,
    turn: int,
    memory_candidates: list[dict] | None = None,
    advance_scene: bool = True,
    event_just_created: bool = False,
) -> dict:
    memory_candidates = memory_candidates or []
    plan = _sanitize_director_plan(result, world_context)
    prev_event = prev.get("event") if isinstance(prev.get("event"), dict) else None
    active = bool(prev_event and prev_event.get("status") == "active")
    offered = bool(prev_event and prev_event.get("status") == "offered")
    event_action = plan["event_action"]
    if event_just_created:
        event_action = "none"
        plan["turn_mode"] = "setup"
        plan["route_key"] = "none"
    elif active and event_action in {"none", "start"}:
        event_action = "continue"
    elif offered and event_action == "continue":
        event_action = "start"

    event = copy.deepcopy(prev_event) if prev_event else None
    event_turns = int((event or {}).get("turns") or 0)
    if event and offered and event_action in {"start", "resolve"}:
        event_turns = 1
        event.update({"status": "active", "start_turn": turn, "turns": event_turns})
    elif event and active and event_action in {"continue", "resolve", "abandon"}:
        event_turns += 1
        event["turns"] = event_turns
    elif event and offered and event_action == "abandon":
        event["status"] = "abandoning"
    elif event:
        event_action = "none"
        event["turns"] = event_turns

    participating = bool(event and event_action in {"start", "continue", "resolve", "abandon"})
    same_intent = active and participating and _same_intent(prev.get("intent"), plan["intent"])
    attempts = int((prev.get("intent") or {}).get("attempts") or 0) + 1 if same_intent else 1
    intent = {
        "key": plan["intent"]["key"] or action[:120],
        "attempts": attempts,
        "same_as_previous": same_intent,
    }

    forced_reasons = []
    if active and attempts >= DIRECTOR_INTENT_MAX_ATTEMPTS:
        plan["intent_resolved"] = True
        forced_reasons.append(render_prompt('engine/pacing/forced_resolution'))
    if event_action in {"resolve", "abandon"}:
        plan["turn_mode"] = "resolve" if event_action == "resolve" else "transition"
        event["status"] = "resolving" if event_action == "resolve" else "abandoning"
    plan["event_action"] = event_action
    plan["event_id"] = event.get("id") if event else None
    plan["plan_id"] = uuid.uuid4().hex
    plan["planned_turn"] = turn
    plan["forced_reasons"] = forced_reasons
    plan["stage"] = (
        copy.deepcopy(_normalize_stage((event or {}).get("stage_snapshot")))
        or copy.deepcopy(_normalize_stage(prev.get("stage")))
    )
    plan["stage_generation"] = (
        _clean_text((event or {}).get("stage_generation"), 64)
        or _clean_text(prev.get("stage_generation"), 64)
    )
    planned = {
        "event": event,
        "intent": intent,
        "current_plan": plan,
        "payoff_state": prev.get("payoff_state"),
        "last_payoff": prev.get("last_payoff"),
        "hook_state": prev.get("hook_state"),
        "last_hook": prev.get("last_hook"),
        "agent_outputs": prev.get("agent_outputs") or {},
        "story_seed": copy.deepcopy(prev.get("story_seed")),
        "last_audit": prev.get("last_audit"),
        "needs_repair": False,
        "scene": _clean_text(prev.get("scene"), 100),
        "scene_turns": int(prev.get("scene_turns") or 0),
        "note": "",
        # 观察层与引导层的跨回合状态必须原样带过去。这几个字段由后台任务
        # （narrative_observer / guidance_conflict）在回合结束后异步写入
        # state["director_state"]，而本函数每回合都会重建 director 状态；漏掉它们
        # 会被下一次 _dynamic_director_state 的 setdefault 重置，导致平缓计数永远
        # 归零、冲突引导再也触发不了。
        "observer_no_conflict_turns": int(prev.get("observer_no_conflict_turns") or 0),
        "event_guidance": copy.deepcopy(prev.get("event_guidance")),
        "event_history": copy.deepcopy(prev.get("event_history") or []),
        "character_setting": copy.deepcopy(prev.get("character_setting")),
        "stage": copy.deepcopy(_normalize_stage(prev.get("stage"))),
        "stage_generation": _clean_text(prev.get("stage_generation"), 64),
        "stage_history": _normalize_stage_history(prev.get("stage_history")),
    }
    return _apply_director_pacing(planned, result, prev) if advance_scene else planned


def _apply_director_pacing(planned: dict, result: dict, prev: dict) -> dict:
    plan = planned["current_plan"]
    pacing = _sanitize_pacing_result(result, bool(plan.get("selected_facts")))
    plan.update(pacing)

    prev_scene = _clean_text(prev.get("scene"), 100)
    scene = plan["scene"] or prev_scene
    if not scene:
        scene_turns = 0
    elif plan["scene_change"] or (prev_scene and scene != prev_scene):
        scene_turns = 1
    else:
        scene_turns = int(prev.get("scene_turns") or 0) + 1
    stale_warning = "继续停留在同一处境逐个细演；本轮应合并节拍或切换场景"
    if scene_turns >= DIRECTOR_SCENE_STALE_TURNS and stale_warning not in plan["must_not"]:
        plan["must_not"].append(stale_warning)
    planned["scene"] = scene
    planned["scene_turns"] = scene_turns
    planned["note"] = plan["note"]
    return planned


def _render_director_plan(state: dict, world_context: dict) -> str:
    plan = state.get("current_plan") if isinstance(state, dict) else None
    if not isinstance(plan, dict):
        return ""
    event = state.get("event") or {}
    lines = [
        render_prompt(
            'engine/narrative/plan/base',
            core=event.get('core') or '无正式事件',
            benefit=event.get('benefit') or '无',
            end_condition=event.get('end_condition') or '当前核心问题得到明确结果',
            intent=(state.get('intent') or {}).get('key') or '未归类',
            attempts=(state.get('intent') or {}).get('attempts', 1),
            intent_resolved='是' if plan.get('intent_resolved') else '否',
            event_ended='是' if plan.get('event_ended') else '否',
            progression_reason=plan.get('progression_reason') or '依据当前局势推动事件产生明确变化',
            progression_direction=plan.get('progression_direction')
            or '让玩家行动产生明确的事件变化',
            objective=plan.get('turn_objective') or plan.get('current_goal') or '直接回应玩家行动',
            action_goal=plan.get('action_goal') or (plan.get('hook') or {}).get('goal') or '无',
        )
    ]
    stage = _normalize_stage(plan.get("stage"))
    if stage:
        lines.append(
            render_prompt(
                "engine/narrative/plan/stage",
                goal=stage["goal"],
                event_budget=stage["event_budget"],
            )
        )
    payoff = plan.get("payoff") if _is_maintained_payoff(plan.get("payoff")) else None
    if payoff:
        lines.extend(
            [
                render_prompt(
                    'engine/narrative/plan/payoff',
                    description=payoff.get('desc'),
                    trigger=payoff.get('trigger'),
                )
            ]
        )
        binding = payoff.get("binding") if _has_payoff_binding(payoff) else {}
        if binding:
            lines.append(
                render_prompt(
                    'engine/narrative/plan/binding',
                    opportunity=binding.get('opportunity_name'),
                    reward=binding.get('reward_name'),
                )
            )
    hook = plan.get("hook") if _is_maintained_hook(plan.get("hook")) else None
    if hook:
        lines.extend(
            [
                render_prompt(
                    'engine/narrative/plan/hook',
                    goal=hook.get('goal'),
                    benefit=event.get('benefit') or '无',
                )
            ]
        )
    if plan.get("forced_reasons"):
        lines.append(
            render_prompt('engine/narrative/plan/forced', reasons='；'.join(plan['forced_reasons']))
        )
    if plan.get("beats"):
        lines.append(render_prompt('engine/narrative/plan/beats', beats=' → '.join(plan['beats'])))
    if plan.get("intent_resolved"):
        lines.append(render_prompt('engine/narrative/plan/intent_resolved'))
    if plan.get("event_ended"):
        lines.append(render_prompt('engine/narrative/plan/event_ended'))
    if plan.get("selected_facts"):
        lines.append(render_prompt('engine/narrative/plan/facts'))
        lines.extend(f"- [{row['id']}] {row['text']}" for row in plan["selected_facts"])
    prohibited = list(plan.get("must_not") or []) + list(world_context.get("forbidden_reveals") or [])
    if prohibited:
        lines.append(
            render_prompt('engine/narrative/plan/prohibited', prohibited='；'.join(prohibited))
        )
    body = "\n".join(lines)
    if len(body) > DIRECTOR_PLAN_MAX_CHARS:
        body = render_prompt(
            'engine/narrative/plan/truncated', body=body[:DIRECTOR_PLAN_MAX_CHARS].rstrip()
        )
    return render_prompt('engine/narrative/plan/wrapper', body=body)


def _render_event_models(state: dict) -> str:
    event = state.get("event") if isinstance(state, dict) else None
    if not isinstance(event, dict):
        return ""
    causal = _clean_markdown(event.get("causal_model"))
    viewpoint = _clean_markdown(event.get("viewpoint_model") or event.get("cognition_model"))
    parts = []
    if causal:
        parts.append(render_prompt('engine/narrative/causal_context', causal=causal))
    if viewpoint:
        parts.append(render_prompt('engine/narrative/viewpoint_context', viewpoint=viewpoint))
    return "\n\n".join(parts)


def _merge_viewpoint_updates(
    viewpoint: str,
    updates: list[str],
    turn: int,
) -> str:
    """Keep the event's base viewpoint plus only its eight newest learned facts."""
    heading = "## 正文后新增认知"
    cleaned = _clean_markdown(viewpoint)
    if heading in cleaned:
        base, existing_section = cleaned.split(heading, 1)
        existing = [
            line.strip()
            for line in existing_section.splitlines()
            if line.strip().startswith("- ")
        ]
    else:
        base = cleaned
        existing = []

    combined = list(existing)
    known = "\n".join([base, *existing])
    for item in updates:
        if item and item not in known:
            combined.append(f"- 第 {turn} 回合：{item}")
            known += "\n" + item
    combined = combined[-VIEWPOINT_UPDATE_LIMIT:]
    if not combined:
        return base.rstrip()
    return _clean_markdown(
        base.rstrip() + "\n\n" + heading + "\n" + "\n".join(combined)
    )


def _finalize_director_state(state: dict, assistant_content: str) -> None:
    director = _dynamic_director_state(state.get("director_state"))
    plan = director.get("current_plan") if isinstance(director.get("current_plan"), dict) else None
    event = director.get("event") if isinstance(director.get("event"), dict) else None
    if not plan or not event:
        state["director_state"] = director
        return
    action = plan.get("event_action")
    stage = _normalize_stage(plan.get("stage"))
    if action == "resolve":
        if stage and stage["event_budget"] == 1:
            # The final stage event stays playable until its outcome is audited.
            event["status"] = "active"
        else:
            event["status"] = "resolved"
            event["ended_turn"] = state["turns"]
    elif action == "abandon":
        event["status"] = "abandoned"
        event["ended_turn"] = state["turns"]
    director["event"] = event
    state["director_state"] = director


def _director_audit_snapshot(state: dict | None) -> dict | None:
    director = (state or {}).get("director_state") or {}
    plan = director.get("current_plan")
    if isinstance(plan, dict):
        snapshot = copy.deepcopy(plan)
        event = director.get("event") or {}
        snapshot["event_end_condition"] = event.get("end_condition", "")
        snapshot["event_core"] = event.get("core", "")
        return snapshot
    stage = _normalize_stage(director.get("stage"))
    if stage:
        return {
            "stage": stage,
            "stage_generation": director.get("stage_generation"),
            "stage_only": True,
        }
    return None


def _schedule_director_audit(
    session_id: str,
    user_content: str | None,
    assistant_content: str,
    turn: int,
) -> None:
    state = _CACHE.get(session_id)
    snapshot = _director_audit_snapshot(state)
    if snapshot is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    background.track(
        loop.create_task(
            _run_director_audit(
                session_id, user_content, assistant_content, turn, snapshot
            )
        ),
        session_id,
        "director_audit",
    )


async def _run_director_audit(
    session_id: str,
    user_content: str | None,
    assistant_content: str,
    turn: int,
    plan: dict,
) -> None:
    try:
        state = _get(session_id)
        character = (state or {}).get("character_state") or {}
        settled_realm = _clean_text(character.get("realm"), 80)
        transcript = (state or {}).get("transcript") or []
        # 开场只有旁白，此后每回合一条玩家行动和一条正文。排除正在审计及之后的回合。
        recent_story = _story_context(state, before_turn=turn) if agemem.enabled(state or {}) else _recent_scene(transcript[:max(0, 2 * turn - 3)])
        messages = _inject_story_seed_messages(
            [
                {
                    "role": "system",
                    "content": render_system_prompt(
                        "engine/audit/system", card=_card(state)
                    ),
                },
                {
                    "role": "user",
                    "content": _director_audit_prompt(
                        plan,
                        user_content or "（新存档开场，玩家尚未行动）",
                        assistant_content,
                        recent_story,
                        settled_realm,
                    ),
                },
            ],
            session_id,
            "director_audit",
        )
        raw = await complete_chat(
            messages,
            temperature=0.1,
            max_tokens=500,
            request_type="director_audit",
            session_id=session_id,
            turn=turn,
        )
        result = _extract_json_object(raw) or {}
        stage_snapshot = _normalize_stage(plan.get("stage"))
        stage_only = bool(plan.get("stage_only"))
        final_stage_event = bool(
            stage_snapshot and stage_snapshot["event_budget"] == 1 and not stage_only
        )
        realm_target = _stage_realm_target(stage_snapshot["goal"]) if stage_snapshot else ""
        agent_event_end_reached = bool(
            result.get("event_end_reached", result.get("end_condition_met", False))
        )
        stage_result = _clean_text(result.get("result"), 16).lower()
        if stage_result not in {"success", "fail"}:
            stage_result = ""
        stage_quote = _clean_text(result.get("stage_evidence"), 240)
        stage_end_verified = bool(
            stage_snapshot
            and (
                stage_result == "success"
                or (final_stage_event and agent_event_end_reached and stage_result == "fail")
            )
            and stage_quote
            and (stage_quote in _narration_body(assistant_content) or stage_quote in recent_story)
            and (stage_result != "success" or not realm_target or settled_realm == realm_target)
        )
        audit = {
            "plan_id": plan.get("plan_id"),
            "turn": turn,
            "fulfilled": bool(result.get("fulfilled")),
            "payoff_triggered": bool(
                result.get("payoff_triggered", result.get("payoff_delivered", False))
            ),
            "event_end_reached": (
                stage_end_verified or (not final_stage_event and not stage_only and agent_event_end_reached)
            ),
            "agent_event_end_reached": agent_event_end_reached,
            "evidence": _clean_text(result.get("evidence"), 360),
            "result": stage_result if stage_end_verified else "",
            "stage_evidence": stage_quote if stage_end_verified else "",
            "violations": _clean_string_list(result.get("violations"), limit=8),
            "note": _clean_text(result.get("note"), 360),
            "viewpoint_updates": _clean_string_list(
                result.get("viewpoint_updates", result.get("cognition_updates")),
                limit=8,
                item_limit=360,
            ),
        }
        state = _CACHE.get(session_id)
        if not state:
            return
        director = _dynamic_director_state(state.get("director_state"))
        current = director.get("current_plan") or {}
        plan_is_current = not stage_only and current.get("plan_id") == plan.get("plan_id")
        stage_only_is_current = stage_only and not current and (
            director.get("stage_generation") == plan.get("stage_generation")
        )
        # Event-plan mutations require the current plan. Stage settlement below
        # uses its own generation identity so a fast next action cannot erase a
        # valid completion from the preceding narrative.
        if (
            plan_is_current and not final_stage_event
            and current.get("event_ended") and not audit["event_end_reached"]
        ):
            audit["event_end_reached"] = True
            audit["event_end_source"] = "progression"
        if plan_is_current or stage_only_is_current:
            director["last_audit"] = audit
        outputs = director.get("agent_outputs") if isinstance(director.get("agent_outputs"), dict) else {}
        if plan_is_current or stage_only_is_current:
            director["agent_outputs"] = {
                **outputs,
                "audit": {
                    "source": "llm",
                    "model": DIRECTOR_LLM_CONFIG.model,
                    "fallback_reason": "",
                    "output": result,
                },
            }
            if plan_is_current:
                director["needs_repair"] = not audit["fulfilled"]
        event = director.get("event") if isinstance(director.get("event"), dict) else None
        if plan_is_current and event and event.get("id") == plan.get("event_id"):
            viewpoint = _clean_markdown(
                event.get("viewpoint_model") or event.get("cognition_model")
            )
            merged_viewpoint = _merge_viewpoint_updates(
                viewpoint, audit["viewpoint_updates"], turn
            )
            if merged_viewpoint != viewpoint:
                event["viewpoint_model"] = merged_viewpoint
            director["event"] = event
        payoff = plan.get("payoff") if _is_maintained_payoff(plan.get("payoff")) else None
        current_payoff = director.get("payoff_state")
        if (
            audit["payoff_triggered"]
            and payoff
            and _is_maintained_payoff(current_payoff)
            and payoff.get("id") == current_payoff.get("id")
        ):
            triggered = {
                **current_payoff,
                "status": "triggered",
                "triggered_turn": turn,
                "trigger_source": "director_audit",
                "evidence": audit["evidence"],
            }
            director["payoff_state"] = None
            director["last_payoff"] = triggered
            if current.get("plan_id") == plan.get("plan_id"):
                current["payoff"] = None
        audited_generation = _clean_text(plan.get("stage_generation"), 64)
        active_generation = _clean_text(director.get("stage_generation"), 64)
        if (
            stage_end_verified
            and audited_generation
            and audited_generation == active_generation
        ):
            active_stage = _normalize_stage(director.get("stage"))
            if active_stage and active_stage.get("goal") == stage_snapshot.get("goal"):
                # A verified goal can settle before the remaining event budget is used.
                result_key = "completed" if audit["result"] == "success" else "failed"
                history = _normalize_stage_history(director.get("stage_history"))
                history.append({
                    "goal": stage_snapshot["goal"],
                    "event_budget": active_stage["event_budget"],
                    "result": result_key,
                    "ended_turn": turn,
                    "evidence": stage_quote,
                })
                director["stage_history"] = _normalize_stage_history(history)
                director["stage"] = None
                director["stage_generation"] = ""
                director["next_event_seed"] = None
                director["next_event_stage"] = None
                audit["stage_result"] = result_key
                if event and (
                    event.get("id") == plan.get("event_id")
                    or event.get("stage_generation") == audited_generation
                ):
                    if event.get("status") not in {"resolved", "abandoned"}:
                        event["status"] = "resolved"
                        event["ended_turn"] = turn
                    event.pop("stage_snapshot", None)
                    event.pop("stage_generation", None)
                    director["event"] = event
                if plan_is_current:
                    current["event_ended"] = True
                    current["event_action"] = "resolve"
                    current["turn_mode"] = "resolve"
                    current["stage"] = copy.deepcopy(stage_snapshot)
                    director["current_plan"] = current
        if (
            plan_is_current
            and not final_stage_event
            and audit["event_end_reached"]
            and event
            and event.get("id") == plan.get("event_id")
            and event.get("status") not in {"resolved", "abandoned"}
            and current.get("plan_id") == plan.get("plan_id")
            and not current.get("event_ended")
        ):
            progression = await _run_audit_end_progression(
                state, director, user_content or "（本轮无玩家行动）", turn,
                audit["evidence"],
            )
            current["event_ended"] = True
            current["event_action"] = "resolve"
            current["turn_mode"] = "resolve"
            current["progression_direction"] = progression.get("direction") or (
                "当前事件已满足结束条件，收束当前事件"
            )
            current["progression_reason"] = progression.get("reason") or (
                "审计已确认事件结束条件满足，因此收束当前事件"
            )
            event["status"] = "resolved"
            event["ended_turn"] = turn
            director["event"] = event
            director["current_plan"] = current
            outputs = director.get("agent_outputs") if isinstance(director.get("agent_outputs"), dict) else {}
            director["agent_outputs"] = {
                **outputs,
                "progression": {
                    "source": "llm",
                    "model": DIRECTOR_LLM_CONFIG.model,
                    "fallback_reason": "audit_event_end",
                    "output": progression,
                },
            }
            audit["progression_after_event_end"] = progression
        state["director_state"] = director
        store.save_director_state(session_id, director)
        store.save_opportunity_reward_binding(session_id, director.get("last_payoff"))
    except Exception:  # noqa: BLE001
        _LOG.exception("director audit failed for session %s turn %s", session_id, turn)


async def _run_audit_end_progression(
    state: dict,
    director: dict,
    action: str,
    turn: int,
    evidence: str,
) -> dict:
    """Ask progression to close an event after audit confirms its end condition."""
    plan = director.get("current_plan") or {}
    pacing = {
        "intent": plan.get("intent") or {
            "key": "（审计确认事件结束）",
            "same_as_previous": False,
        },
        "resolved": True,
    }
    event_core = str((director.get("event") or {}).get("core") or "").strip()
    recall_query = "\n\n".join(part for part in (
        event_core,
        _story_context(state, latest=True),
        action,
        evidence,
    ) if part)
    memories = _compact_memories(_recall_world_memory(state, recall_query))
    messages = _director_progression_messages(
        state, action, director, pacing, memories,
    )
    messages.append(
        {
            "role": "user",
            "content": (
                render_prompt(
                    'engine/progression/audit_feedback', evidence=_clean_text(evidence, 360)
                )
            ),
        }
    )
    result, _meta = await _call_director_agent(
        messages,
        "director_progression",
        DIRECTOR_PROGRESSION_MAX_TOKENS,
        state.get("session_id"),
    )
    result = result if isinstance(result, dict) else {}
    return {**result, "ended": True}


def _compact_audit_plan(plan: dict) -> dict:
    stage = _normalize_stage(plan.get("stage"))
    return {
        "turn_mode": plan.get("turn_mode"),
        "required_outcome": plan.get("turn_objective") or plan.get("current_goal"),
        "event_core": plan.get("event_core"),
        "event_end_condition": plan.get("event_end_condition"),
        "stage": stage,
        **({"stage_only": True} if plan.get("stage_only") else {}),
        "stage_generation": _clean_text(plan.get("stage_generation"), 64),
        "beats": plan.get("beats") or [],
        "selected_fact_ids": [
            row.get("id") for row in (plan.get("selected_facts") or []) if row.get("id")
        ],
    }


def _director_audit_prompt(
    plan: dict, action: str, assistant_content: str, recent_story: str = "",
    settled_realm: str = "",
) -> str:
    status = _STATUS_RE.search(assistant_content)
    parts = [
        render_prompt(
            'engine/audit/user',
            plan=_stable_json(_compact_audit_plan(plan)),
            action=action,
            recent_story=recent_story or '（暂无）',
            narrative=_narration_body(assistant_content),
            settled_realm=settled_realm or '（无记录）',
        )
    ]
    if status:
        parts.append(render_prompt('shared/status_panel', status=status.group(1).strip()))
    return "\n\n".join(parts)


# ---- 旧导演模块：只保留代码兼容，新的生成链路不再调用 ----

def _scene_push_line() -> str:
    """场景黏太久时给 GM 的切场指导行（收束当前处境、跳时/换地、并合冗余节拍）。"""
    return render_prompt('legacy/director/scene_push')


def _director_injection(state: dict) -> str:
    """把导演状态渲染成给 GM 的注入块。无爽点方向且场景未黏时返回 ""（不注入）。

    守住"上膛不开枪"：块内只给背景压力与机会（剧情指导），并声明玩家行动仍决定走向；
    armed 时附上触发条件与兑现方向，供 GM 在玩家跨线的同一轮当场兑现；
    场景黏太久则追加切场指导（独立于爽点，留白期也注入）。
    """
    if not state:
        return ""
    stale = int(state.get("scene_turns") or 0) >= DIRECTOR_SCENE_STALE_TURNS
    cooldown = state.get("phase") == "cooldown"
    payoff = state.get("payoff")
    guidance = (payoff.get("guidance") or "").strip() if isinstance(payoff, dict) else ""

    # 留白期不注入爽点方向；但若场景黏住，仍要注入切场指导（切场独立于爽点）
    if cooldown or not guidance:
        if stale:
            return render_prompt('legacy/director/scene_only', scene_push=_scene_push_line())
        return ""

    lines = [
        render_prompt('legacy/director/header'),
        render_prompt('legacy/director/guidance', guidance=guidance),
    ]
    if payoff.get("armed"):
        trigger = (payoff.get("trigger") or "").strip()
        desc = (payoff.get("desc") or "").strip()
        if trigger:
            lines.append(
                render_prompt('legacy/director/trigger', trigger=trigger, description=desc)
            )
        lines.append(render_prompt('legacy/director/untriggered'))
    if stale:
        lines.append(_scene_push_line())
    body = "\n".join(lines)
    if len(body) > DIRECTOR_INJECT_MAX_CHARS:
        body = body[:DIRECTOR_INJECT_MAX_CHARS].rstrip()
    return render_prompt('legacy/director/wrapper', body=body)


def _schedule_director(
    session_id: str,
    user_content: str | None,
    assistant_content: str,
    turn: int,
) -> None:
    """后台跑导演思维链；无运行中的事件循环时跳过，不影响主流程（降级）。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    background.track(
        loop.create_task(
            _run_director(session_id, user_content, assistant_content, turn)
        ),
        session_id,
        "director_legacy",
    )


async def _run_director(
    session_id: str,
    user_content: str | None,
    assistant_content: str,
    turn: int,
) -> None:
    """调导演 LLM 更新爽点状态；解析失败/异常则保留旧状态（降级不注入错值）。"""
    state = _CACHE.get(session_id)
    if state is None:
        return
    prev = state.get("director_state") or {}
    try:
        raw = await complete_chat(
            [
                {
                    "role": "system",
                    "content": render_system_prompt(
                        "legacy/director/system", card=_card(state)
                    ),
                },
                {
                    "role": "user",
                    "content": _director_user_prompt(
                        user_content, assistant_content, turn, prev
                    ),
                },
            ],
            temperature=0.4,
            max_tokens=700,
            request_type="legacy_director",
            session_id=session_id,
            turn=turn,
        )
        result = _extract_json_object(raw)
        if result is None:
            return
        new_state, buried = _apply_director_result(prev, result, turn)
        state["director_state"] = new_state
        store.save_director_state(session_id, new_state)
        if buried:
            current = store.append_world_memory(session_id, [buried])
            if current is not None:
                state["world_memory"] = current
    except Exception:  # noqa: BLE001
        _LOG.exception("director failed for session %s turn %s", session_id, turn)


def _director_user_prompt(user_content: str | None, assistant_content: str, turn: int, prev: dict) -> str:
    body = _narration_body(assistant_content)
    status = _STATUS_RE.search(assistant_content)
    action = user_content if user_content is not None else "（开始这一世）"
    phase = prev.get("phase") or "active"
    scene = (prev.get("scene") or "（未标注）").strip()
    scene_turns = int(prev.get("scene_turns") or 0)
    parts = [
        render_prompt(
            'legacy/director/user',
            turn=turn,
            phase=phase,
            scene=scene,
            scene_turns=scene_turns,
            stale_turns=DIRECTOR_SCENE_STALE_TURNS,
            action=action,
            body=body,
        )
    ]
    if status:
        parts.append(render_prompt('shared/status_panel', status=status.group(1).strip()))
    parts.append(
        render_prompt('legacy/director/previous_state', state=json.dumps(prev, ensure_ascii=False))
    )
    return "\n\n".join(parts)


def _apply_director_result(prev: dict, result: dict, turn: int) -> tuple[dict, dict | None]:
    """把导演 LLM 的判断并进状态，并做 Python 侧兜底夹逼（drift/cooldown/字段校验）。

    返回 (新状态, 可选的暗线世界记忆项)。留白/偏离/停滞主要由 LLM 在提示词约束下更新，
    这里只兜底：连续偏离达 K 强制留白、留白到点转回 active、abandon/fired 一律进留白。
    """
    prev = prev if isinstance(prev, dict) else {}
    phase = prev.get("phase") or "active"
    drift_turns = int(prev.get("drift_turns") or 0)
    buried: dict | None = None

    # 场景追踪（独立于爽点，各分支通用）：场景没变则黏着计数 +1，变了则归零
    scene, scene_turns = _track_scene(prev, result)

    # 留白期：到点转回 active，其余保持无爽点
    if phase == "cooldown":
        cooldown_until = int(prev.get("cooldown_until") or 0)
        new_state = {
            "payoff": None,
            "phase": "cooldown" if turn < cooldown_until else "active",
            "cooldown_until": cooldown_until,
            "drift_turns": 0,
            "scene": scene,
            "scene_turns": scene_turns,
            "last_fired": prev.get("last_fired"),
            "note": (result.get("note") or "").strip(),
        }
        return new_state, None

    payoff_in = result.get("payoff") if isinstance(result.get("payoff"), dict) else None
    fired = bool(result.get("fired"))
    abandon = bool(result.get("abandon"))
    drift = bool(result.get("drift"))

    # 连续偏离累计；达阈值强制废弃
    drift_turns = drift_turns + 1 if drift else 0
    if drift_turns >= DIRECTOR_DRIFT_K:
        abandon = True

    # 退场（兑现或废弃）→ 埋暗线（仅废弃时）+ 进入留白
    if fired or abandon:
        outcome = "fired" if fired else "abandoned"
        src = payoff_in if isinstance(payoff_in, dict) else prev.get("payoff")
        desc = (src or {}).get("desc", "") if isinstance(src, dict) else ""
        if abandon and not fired:
            thread = (result.get("buried_thread") or "").strip()
            if thread:
                buried = {
                    "id": uuid.uuid4().hex,
                    "scope": "event",
                    "type": "plot",
                    "text": thread,
                    "entities": [],
                    "turn": turn,
                    "importance": 0.4,
                    "source": "director",
                    "ts": time.time(),
                }
        new_state = {
            "payoff": None,
            "phase": "cooldown",
            "cooldown_until": turn + DIRECTOR_COOLDOWN_TURNS,
            "drift_turns": 0,
            "scene": scene,
            "scene_turns": scene_turns,
            "last_fired": {"desc": desc, "outcome": outcome, "turn": turn},
            "note": (result.get("note") or "").strip(),
        }
        return new_state, buried

    # 正常维护当前爽点
    payoff_out = _sanitize_payoff(payoff_in, prev.get("payoff"), turn)
    if payoff_out is not None:
        # 提速硬闸：玩家连续配合（proximity 高）满 CONVERGE 轮，或养满 MAX_INCUBATE 轮，
        # 强制上膛——不靠 LLM 自觉，别把配合的玩家晾着空转。
        if payoff_out["proximity"] >= DIRECTOR_PROXIMITY_HI:
            payoff_out["converge_turns"] = payoff_out["converge_turns"] + 1
        else:
            payoff_out["converge_turns"] = 0
        incubated = turn - int(payoff_out["start_turn"])
        if (
            payoff_out["converge_turns"] >= DIRECTOR_CONVERGE_TURNS
            or incubated >= DIRECTOR_MAX_INCUBATE
        ):
            payoff_out["armed"] = True
    new_state = {
        "payoff": payoff_out,
        "phase": "active",
        "cooldown_until": int(prev.get("cooldown_until") or 0),
        "drift_turns": drift_turns,
        "scene": scene,
        "scene_turns": scene_turns,
        "last_fired": prev.get("last_fired"),
        "note": (result.get("note") or "").strip(),
    }
    return new_state, None


def _track_scene(prev: dict, result: dict) -> tuple[str, int]:
    """维护「当前场景标签 + 已黏轮数」。

    导演每轮回报一句 scene 标签；与上轮相同则黏着计数 +1，不同（切场了）则归零。
    result 未给 scene 时沿用旧标签并继续计数（视作仍在原场景），避免漏报导致计数被清。
    """
    prev_scene = (prev.get("scene") or "").strip()
    prev_turns = int(prev.get("scene_turns") or 0)
    new_scene = (result.get("scene") or "").strip()
    changed = bool(result.get("scene_change"))
    if not new_scene:
        # 导演没报场景：默认仍在原地，继续累计
        return prev_scene, prev_turns + 1
    if changed or (prev_scene and new_scene != prev_scene):
        return new_scene, 0
    return new_scene, prev_turns + 1


def _sanitize_payoff(payoff_in: dict | None, prev_payoff, turn: int) -> dict | None:
    """校验/夹逼爽点字段；desc 缺失视为无爽点。"""
    if not isinstance(payoff_in, dict):
        return None
    desc = (payoff_in.get("desc") or "").strip()
    if not desc:
        return None

    def _clip(v):
        try:
            return max(0.0, min(1.0, float(v)))
        except (TypeError, ValueError):
            return 0.0

    start_turn = turn
    same = isinstance(prev_payoff, dict) and prev_payoff.get("desc") == desc
    if same:
        start_turn = int(prev_payoff.get("start_turn") or turn)
    # converge_turns 由 _apply_director_result 依 proximity 逐轮夹逼；此处只沿用/清零
    converge_turns = int(prev_payoff.get("converge_turns") or 0) if same else 0
    return {
        "desc": desc,
        "trigger": (payoff_in.get("trigger") or "").strip(),
        "guidance": (payoff_in.get("guidance") or "").strip(),
        "armed": bool(payoff_in.get("armed")),
        "maturity": _clip(payoff_in.get("maturity")),
        "proximity": _clip(payoff_in.get("proximity")),
        "start_turn": start_turn,
        "converge_turns": converge_turns,
    }


def _trim(state: dict) -> None:
    """Roll history only on summary boundaries so cache prefixes stay stable."""
    messages = state["messages"]
    system, rest = messages[0], messages[1:]
    if state["turns"] % SUMMARY_INTERVAL != 0:
        return
    keep = RECENT_RAW_ROUNDS * 2
    older = rest[:-keep] if len(rest) > keep else []
    if older:
        lines = []
        for message in older:
            if message.get("role") == "user":
                text = str(message.get("content") or "").strip()
                if text:
                    lines.append("玩家：" + text[:120])
            elif message.get("role") == "assistant":
                text = _narration_body(str(message.get("content") or ""))
                if text:
                    lines.append("结果：" + text[:220])
        added = "\n".join(lines)
        summary = "\n".join(part for part in (state.get("stage_summary") or "", added) if part)
        state["stage_summary"] = summary[-STAGE_SUMMARY_MAX_CHARS:]
        state["summary_turn"] = state["turns"]
        rest = rest[-keep:]
    state["messages"] = [system] + rest


# ---- 物品影子库（供前端读档/流结束后渲染冷热分组）----

def get_character_state(session_id: str) -> dict | None:
    """返回主角当前状态快照；存档不存在返回 None。"""
    state = _get(session_id)
    return None if state is None else state.get("character_state", {})


def get_inventory(session_id: str) -> list[dict] | None:
    """返回物品库视图，每件带 hot 标记（供前端分组：热=关注区，冷=折叠区）。

    hot = turn - last_turn < HOT_TURNS。存档不存在返回 None。
    """
    state = _get(session_id)
    if state is None:
        return None
    turn = state["turns"]
    view = []
    for it in state["inventory"]:
        view.append({
            "name": it.get("name", ""),
            "attrs": it.get("attrs", ""),
            "kind": it.get("kind", ""),
            "whereabouts": it.get("whereabouts", ""),
            "hot": turn - int(it.get("last_turn", 0)) < HOT_TURNS,
        })
    return view


# ---- 世界记忆（含问询旁路）----

def get_world_memory(session_id: str) -> list[dict] | None:
    state = _get(session_id)
    return None if state is None else state["world_memory"]


def get_director_state(session_id: str) -> dict | None:
    """返回导演状态（供前端调试/展示）；存档不存在返回 None。"""
    state = _get(session_id)
    return None if state is None else _dynamic_director_state(state.get("director_state"))


def get_world_state(session_id: str) -> dict | None:
    """返回主角的地理位置和知识视野；存档不存在返回 None。"""
    if not exists(session_id):
        return None
    return constraints.get_world_state(session_id)


def get_turns(session_id: str) -> int | None:
    """返回当前回合数；存档不存在返回 None。"""
    state = _get(session_id)
    return None if state is None else state["turns"]


def get_llm_request_metrics(session_id: str, limit: int = 30) -> list[dict] | None:
    return store.list_llm_request_metrics(session_id, limit)


def get_agent_token_stats(session_id: str) -> dict | None:
    return store.get_agent_token_stats(session_id)


def get_agent_traces(
    session_id: str, *, turn: int | None = None, limit: int = 100,
    include_content: bool = False, updated_after: float | None = None,
    additional_session_ids: tuple[str, ...] = (),
) -> list[dict] | None:
    if not exists(session_id):
        return None
    for trace_sid in (session_id, *additional_session_ids):
        if store.exists(trace_sid):
            store.reap_stale_agent_traces(trace_sid)
    return store.list_agent_traces(
        session_id, turn=turn, limit=limit, include_content=include_content,
        updated_after=updated_after, additional_sids=additional_session_ids,
    )


def commit_inquiry_memory(session_id: str, question: str, answer: str) -> None:
    """把一次问答追加进世界记忆并落盘（不碰 messages/transcript）。"""
    state = _get(session_id)
    if state is None:
        return
    item = {
        "id": uuid.uuid4().hex,
        "scope": "event",
        "type": "qa",
        "text": f"问：{question}　答：{answer}",
        "entities": [],
        "turn": state["turns"],
        "importance": 0.7,
        "source": "inquiry",
        "q": question,
        "a": answer,
        "ts": time.time(),
    }
    if agemem.enabled(state):
        items = state["world_memory"] + [item]
        if store.save_agemem(session_id, items=items, expected_turn=state["turns"], outside_run=True, expected_items=state["world_memory"]):
            state["world_memory"] = items
        else:
            raise ValueError("存档正在推进或记忆已变化，请重试问询")
        return
    current = store.append_world_memory(session_id, [item])
    state["world_memory"] = current if current is not None else state["world_memory"] + [item]


def delete_world_memory(session_id: str, index: int) -> list[dict] | None:
    """按下标删除一条世界记忆，落盘并返回新列表；下标越界或存档不存在返回 None。"""
    state = _get(session_id)
    if state is None:
        return None
    world_memory = state["world_memory"]
    if not (0 <= index < len(world_memory)):
        return None
    if agemem.enabled(state):
        items = [item for i, item in enumerate(world_memory) if i != index]
        if not store.save_agemem(session_id, items=items, expected_turn=state["turns"], outside_run=True, expected_items=state["world_memory"]):
            return None
        state["world_memory"] = items
        return items
    world_memory.pop(index)
    store.save_world_memory(session_id, world_memory)
    return world_memory


def get_lore(session_id: str) -> list[dict] | None:
    """兼容旧接口命名：返回世界记忆。"""
    return get_world_memory(session_id)


def commit_lore(session_id: str, question: str, answer: str) -> None:
    """兼容旧接口命名：把问询写成 qa 类型世界记忆。"""
    commit_inquiry_memory(session_id, question, answer)


def delete_lore(session_id: str, index: int) -> list[dict] | None:
    """兼容旧接口命名：删除世界记忆。"""
    return delete_world_memory(session_id, index)


# ---- 存档管理（转发到 store）----

def list_saves(user_id: str = store.DEFAULT_USER_ID) -> list[dict]:
    return store.list_saves(user_id)


def rename(
    session_id: str, name: str, user_id: str = store.DEFAULT_USER_ID
) -> bool:
    return store.rename(session_id, name, user_id)


def delete(
    session_id: str, user_id: str = store.DEFAULT_USER_ID
) -> bool:
    deleted = store.delete(session_id, user_id)
    if deleted:
        _CACHE.pop(session_id, None)
    return deleted
