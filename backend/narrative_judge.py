"""Evaluate committed story turns independently of the generation workflow."""

import asyncio
import json
import logging
import time

from sqlalchemy import select, tuple_, update

import db
import game
import llm
import prompts
import run_store

LOG = logging.getLogger(__name__)
JUDGMENTS = db.narrative_judgments
POLL_SECONDS = 2
JOB_TIMEOUT = 180
CONFLICT_TYPES = {"人物", "物品", "状态", "事件", "关系", "设定", "地点", "时间", "其他"}


def _story_turns(transcript: list[dict], target_turn: int) -> list[dict]:
    turns = []
    action = None
    for block in transcript:
        if block["role"] == "player":
            action = block["text"]
        elif block["role"] == "narration":
            turns.append({
                "turn": len(turns) + 1,
                "action": action,
                "narration": game._narration_body(block["text"]),
            })
            action = None
            if len(turns) == target_turn:
                return turns
    raise ValueError("target turn missing from committed transcript")


def _validate(raw: str, history: dict[int, str], narration: str) -> dict:
    verdict = json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
    if not isinstance(verdict, dict):
        raise ValueError("judge verdict must be an object")
    has_conflict = verdict.get("has_conflict")
    conflicts = verdict.get("conflicts")
    if type(has_conflict) is not bool or not isinstance(conflicts, list) or has_conflict != bool(conflicts):
        raise ValueError("invalid judge verdict")

    findings = []
    for item in conflicts:
        if not isinstance(item, dict) or item.get("type") not in CONFLICT_TYPES:
            raise ValueError("invalid conflict type")
        turn = item.get("historical_turn")
        if type(turn) is not int or turn not in history:
            raise ValueError("invalid historical turn")
        historical = item.get("historical_evidence")
        current = item.get("current_evidence")
        reason = item.get("reason")
        if not all(isinstance(value, str) and value.strip() for value in (historical, current, reason)):
            raise ValueError("incomplete conflict evidence")
        if historical not in history[turn] or current not in narration:
            raise ValueError("conflict evidence must quote both turns verbatim")
        finding = {
            "type": item["type"],
            "historical_turn": turn,
            "historical_evidence": historical,
            "current_evidence": current,
            "reason": reason,
        }
        if finding not in findings:
            findings.append(finding)
    return {"status": "completed", "has_conflict": has_conflict, "conflicts": findings}


async def _judge(save_id: str, turn: int) -> dict:
    async with run_store.engine().connect() as connection:
        transcript = await connection.scalar(select(db.saves.c.transcript).where(db.saves.c.id == save_id))
    if transcript is None:
        raise ValueError("save no longer exists")
    turns = _story_turns(json.loads(transcript), turn)
    target = turns.pop()
    if not turns:
        return {"status": "no_history"}
    history = {row["turn"]: row["narration"] for row in turns}
    messages = [
        {"role": "system", "content": prompts.render_prompt("observation/consistency/system").rstrip()},
        {"role": "user", "content": json.dumps({"history": turns, "target": target}, ensure_ascii=False)},
    ]
    config = llm.config_from_env("JUDGE_LLM")
    for attempt in range(3):
        raw = await llm.complete_chat(
            messages, config=config, temperature=0, max_tokens=1600,
            request_type="narrative_judge", session_id=save_id, turn=turn,
        )
        try:
            return _validate(raw, history, target["narration"])
        except (ValueError, TypeError):
            if attempt == 2:
                raise
            messages = messages[:2] + [{
                "role": "user",
                "content": "上次结果未通过 JSON 或逐字证据校验。请重新评估，所有引用必须与原文完全相同。",
            }]


async def list_recent(save_id: str) -> list[dict]:
    async with run_store.engine().connect() as connection:
        rows = await connection.execute(
            select(JUDGMENTS.c.turn, JUDGMENTS.c.result)
            .where(JUDGMENTS.c.save_id == save_id)
            .order_by(JUDGMENTS.c.turn.desc())
            .limit(20)
        )
        return [{"turn": row.turn, **(row.result or {"status": "pending"})} for row in rows]


async def _process_next() -> bool:
    now = time.time()
    lease_until = now + JOB_TIMEOUT + 30
    available = (JUDGMENTS.c.result.is_(None), JUDGMENTS.c.lease_until <= now)
    oldest = (
        select(JUDGMENTS.c.save_id, JUDGMENTS.c.turn)
        .where(*available)
        .order_by(JUDGMENTS.c.queued_at)
        .limit(1)
    )
    async with run_store.engine().begin() as connection:
        job = (await connection.execute(
            update(JUDGMENTS)
            .where(*available, tuple_(JUDGMENTS.c.save_id, JUDGMENTS.c.turn).in_(oldest))
            .values(lease_until=lease_until)
            .returning(JUDGMENTS.c.save_id, JUDGMENTS.c.turn)
        )).first()
    if job is None:
        return False

    finish = update(JUDGMENTS).where(
        JUDGMENTS.c.save_id == job.save_id,
        JUDGMENTS.c.turn == job.turn,
        JUDGMENTS.c.lease_until == lease_until,
    )
    try:
        async with asyncio.timeout(JOB_TIMEOUT):
            result = await _judge(job.save_id, job.turn)
    except asyncio.CancelledError:
        async with run_store.engine().begin() as connection:
            await connection.execute(finish.values(lease_until=0))
        raise
    except Exception:
        LOG.exception("Narrative judge failed for save %s turn %s", job.save_id, job.turn)
        result = {"status": "failed"}
    async with run_store.engine().begin() as connection:
        await connection.execute(finish.values(result=result, lease_until=0))
    return True


async def run() -> None:
    while True:
        try:
            if await _process_next():
                continue
        except Exception:
            LOG.exception("Narrative judge queue failed")
        await asyncio.sleep(POLL_SECONDS)
