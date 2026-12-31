"""Release acceptance, spec 10.4 MCP row ("MCP reads agree with `/status`."): every replay runs
through the runtime, the Bot answering Telegram `/status`, `mcp_answer`, the Unix socket and the
SDK client, and after every 30 s step each tool's answer agrees with `/status`. It imports the SDK
directly, so a run without the `app` extra fails instead of skipping this gate."""

import asyncio

import pytest
from app_rig import REPLAYS, build_from_replay, drive_replay, msg
from mcp import Client
from tcc_app.commands import NO_WORKS, REFUSAL_HIDDEN
from tcc_app.main import mcp_answer
from tcc_app.mcp_server import build as build_server
from tcc_app.web import start_readout

ALL_REPLAYS = sorted(p.stem for p in REPLAYS.glob("*.yaml"))  # the single- and two-profile replays
# The longest replay runs twice, each run reading every other step, so two workers can share it.
LONGEST = "two_profiles_different_days"
RUNS = [
    *(pytest.param(name, 0, 1, id=name) for name in ALL_REPLAYS if name != LONGEST),
    *(pytest.param(LONGEST, i, 2, id=f"{LONGEST}-{i}", marks=pytest.mark.longest) for i in (0, 1)),
]

WARNINGS = ("  NS data: not fresh", "  NS data: fresh, last poll failed", "Planned-works check:",
            "Profile file refused: ", "Your NS key was rejected.", "State cannot be saved",
            "Delivery not confirmed yet")  # fmt: skip


def _is_warning(line: str) -> bool:
    return (
        line.startswith(WARNINGS)
        or line.endswith(" alerts not delivered yet.")
        or ("NS moved your" in line)
    )


@pytest.mark.parametrize(("name", "first", "every"), RUNS)
async def test_mcp_reads_agree_with_status(tmp_path, tg, sock, name, first, every):  # 10.4
    app, rp = build_from_replay(tmp_path, tg, REPLAYS / f"{name}.yaml")
    server = await start_readout(sock, mcp_answer(app))
    checks = steps = 0
    hidden = f"Profile file refused: {REFUSAL_HIDDEN}"  # MCP never echoes the raw refusal (Task 6)
    async with Client(build_server(sock)) as c:

        async def check() -> None:
            nonlocal checks, steps
            steps += 1
            if (steps - 1) % every != first:
                return
            before = len(tg.sent)
            await app.bot.handle(msg(app, "/status", 1000 + checks))
            status = "\n".join(m["text"] for m in tg.sent[before:])  # every part split_text sent
            shown = [
                hidden if x.startswith("Profile file refused: ") else x for x in status.splitlines()
            ]
            lines = set(shown)
            pids = [p.id for p in app.rt.view().profiles]

            # All tools read the same state while the replay clock waits here.
            async def read_profile(pid):
                results = await asyncio.gather(
                    c.call_tool("get_status", {"profile": pid}),
                    c.call_tool("get_next_connections", {"profile": pid, "direction": "outbound"}),
                    c.call_tool("get_next_connections", {"profile": pid, "direction": "return"}),
                    c.call_tool("get_works_ahead", {"profile": pid}),
                )
                return tuple(result.structured_content for result in results)

            snapshots = await asyncio.gather(*(read_profile(pid) for pid in pids))
            for st, outbound, inbound, wa in snapshots:
                warns = {x for x in st["text"].splitlines() if _is_warning(x)}
                if len(pids) == 1:
                    assert st["text"].splitlines() == shown
                else:  # one profile's status is a part of the whole
                    assert set(st["text"].splitlines()) <= lines | {
                        "No journey is being followed now."
                    }
                for nc in (outbound, inbound):
                    assert warns <= set(nc["text"].splitlines())  # every warning, not a subset
                    assert set(nc["text"].splitlines()) <= lines | {
                        "No journey is being followed now.",
                        hidden,
                    }
                    for j in nc["journeys"]:
                        if (g := j["next_good"]) is not None:
                            assert (
                                f"  next good connection: {g['departure']} from {g['from']}"
                                in lines
                            )
                assert warns <= set(wa["text"].splitlines())
                assert set(wa["text"].splitlines()) <= lines | {
                    NO_WORKS,
                    "Planned-works check: not run yet",
                    hidden,
                }
            checks += 1

        await drive_replay(app, rp, each=check)
    server.close()
    assert checks > 0
