"""The judge operator asks a grader you supply; specs that use it need the async matcher."""

# region judge
import asyncio

from viewportai.core import JudgeRequest, JudgeVerdict, amatch


async def polite(request: JudgeRequest) -> JudgeVerdict:
    return JudgeVerdict(passed="please" in str(request.value).lower(), score=0.9)


async def main() -> None:
    result = await amatch(
        {"reply": {"judge": {"rubric": "polite", "threshold": 0.8}}}, {"reply": "Please hold."}, judge=polite
    )
    print(str(result.passed).lower())  # true


asyncio.run(main())
# endregion judge
