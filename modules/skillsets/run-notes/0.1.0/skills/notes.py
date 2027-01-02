"""Run space note skill.

태스크의 run 에 묶인 ``ctx.memory`` (TaskMemory) 로 쓴다 — skill 은 run 을 고르지 못하고
서비스가 ``source.run_id`` 를 채운다 (09 Scope Rules 1).
"""

from __future__ import annotations

from aaestro.core.skill import SkillContext, skill


@skill
async def remember(ctx: SkillContext, note: str, space: str = "run::scratch") -> str:
    """이 run 의 run space 에 메모 하나를 기록합니다.

    Args:
        note: 기록할 메모
        space: run space 참조
    """
    if ctx.memory is None:
        # 조용히 건너뛰면 모델이 기록됐다고 오해한다
        raise RuntimeError("memory access is not available")
    stored = await ctx.memory.append(space, kind="observation", content=note)
    return str(stored.entry_id)
