"""End-to-end: launch the real server over stdio with the official MCP client and walk the whole flow."""
import asyncio, json, os, shutil, stat, sys, tempfile
from pathlib import Path
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent.parent


async def call(s, name, **args):
    r = await s.call_tool(name, args)
    data = r.structuredContent or json.loads(r.content[0].text)
    return data.get("result", data) if set(data) == {"result"} else data


async def main():
    tmp = tempfile.mkdtemp()  # some filesystems are noexec, so run the fake from a temp dir
    fake = shutil.copy(ROOT / "tests" / "fake_winget.py", tmp)
    os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)
    env = {**os.environ, "WINGET_PATH": fake}
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "main.py")], env=env, cwd=str(ROOT))
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        tools = [t.name for t in (await s.list_tools()).tools]
        print("TOOLS:", tools)
        assert len(tools) == 6

        c = await call(s, "check_app_status", app="7zip")
        print("CHECK:", c["installed"], [m["id"] for m in c["available_matches"]]); assert c["ok"]

        bad = await call(s, "check_app_status", app="--evil")
        print("BAD:", bad["error"]["code"]); assert bad["error"]["code"] == "INVALID_INPUT"

        vs = await call(s, "build_install_plan", app="Visual Studio")
        print("VS questions:", [q["param"] for q in vs["questions"]]); assert vs["status"] == "needs_user_decision"
        vs2 = await call(s, "build_install_plan", app="Visual Studio 2022 community", workloads=["ManagedDesktop"])
        print("VS plan:", vs2["command_preview"]); assert vs2["status"] == "ready_for_confirmation"

        amb = await call(s, "build_install_plan", app="zip")
        print("AMBIGUOUS:", amb["status"], [o["value"] for o in amb["questions"][0]["options"]])

        plan = await call(s, "build_install_plan", app="7zip")
        pid = plan["plan_id"]; print("PLAN:", plan["command_preview"])

        gate = await call(s, "start_install", plan_id=pid)
        print("GATE:", gate["state"]); assert gate["state"] == "needs_confirmation"

        t0 = asyncio.get_event_loop().time()
        st = await call(s, "start_install", plan_id=pid, confirm=True)
        print("START returned in %.2fs:" % (asyncio.get_event_loop().time() - t0), st["job_id"], st["state"])
        assert st["state"] == "running"
        dup = await call(s, "start_install", plan_id=pid, confirm=True)
        print("DUP:", dup["error"]["code"]); assert dup["error"]["code"] == "JOB_ALREADY_RUNNING"

        while True:
            g = await call(s, "get_install_status", job_id=st["job_id"])
            print("  poll:", g["state"], g.get("progress"))
            if g["state"] != "running": break
            await asyncio.sleep(0.7)
        assert g["state"] == "completed" and g["exit_code"] == 0, g
        print("LOG:", g["recent_log"])

        v = await call(s, "verify_installation", app="7zip")
        print("VERIFY:", v["verified"], v["summary"]); assert v["verified"]

        again = await call(s, "start_install", plan_id=pid, confirm=True)
        print("REPLAY:", again["error"]["code"]); assert again["error"]["code"] == "PLAN_ALREADY_USED"

        plan2 = await call(s, "build_install_plan", app="7zip")
        j2 = await call(s, "start_install", plan_id=plan2["plan_id"], confirm=True)
        gate = await call(s, "cancel_install", job_id=j2["job_id"])
        print("CANCEL GATE:", gate["cancelled"]); assert gate["cancelled"] is False
        done = await call(s, "cancel_install", job_id=j2["job_id"], confirm=True)
        print("CANCEL:", done["state"]); assert done["state"] == "cancelled"

        miss = await call(s, "get_install_status", job_id="job-deadbeef")
        print("MISSING:", miss["error"]["code"])
    print("ALL OK")

asyncio.run(main())
