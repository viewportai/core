"""What core gives you directly, in one run: the YAML subset parser, a compiled matcher, recording under a fake clock,
secret redaction, and a tool server that answers a call instead of running the tool. No API key, no network.

Twin: examples/ts/runtime-tour/main.ts (prints the same lines).
"""

# region tour
import asyncio
import os

from pydantic import SecretStr

from viewportai.core import SpecError, compile_matcher, stable_json, tool, tool_server, trace
from viewportai.core.testing import FakeClock, SequentialIds
from viewportai.core.yaml import load_yaml

# A fixed demo key so the marker below is reproducible; real deployments use `openssl rand -hex 32`.
os.environ["VIEWPORT_REDACT_KEY"] = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"


@tool
async def charge_card(amount: float, card_token: SecretStr) -> dict[str, str]:
    """Charge a card."""
    raise RuntimeError("never runs: the tool server answers")


# One parser, written line for line in both languages: the same YAML loads to the same value everywhere.
expected = compile_matcher(load_yaml("tool_name: charge_card\nargs: { amount: { lte: 100 } }\n").value)


# The tool server answers where the tool body would run; Evals replays recorded results this way.
def replay(call: object) -> dict[str, object]:
    return {"result": {"charge_id": "ch_1"}}


async def main() -> None:
    async with trace(clock=FakeClock(), ids=SequentialIds()) as t:
        with tool_server(replay, warn=False):
            await charge_card(42.5, "tok_4242")

    call = t.trajectory.tool_calls()[0]
    print(call.id, call.started_at)
    print(stable_json(call.args))  # the server got "tok_4242"; the recording holds a marker
    print(stable_json(call.result), stable_json(call.attributes))
    print(expected.match(call).status)  # pass

    try:
        load_yaml("args:\n  amount: 1\n  amount: 2\n", file="case.yaml")
    except SpecError as err:
        print(err)


asyncio.run(main())
# endregion
