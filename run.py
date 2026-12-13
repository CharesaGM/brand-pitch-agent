"""Brand Pitch Agent launcher. The repo is public, so the agent's code and data stay encrypted (STATE_KEY secret).
The code is unlocked only inside the GitHub Actions run, the agent's own output goes to an encrypted log, and the
readable copies are removed again before anything is saved. Public run logs show only a one-line summary."""
import contextlib, datetime, glob, io, os, runpy, sys, tarfile
from cryptography.fernet import Fernet

F = Fernet(os.environ["STATE_KEY"].strip().encode())
CODE = ["agent.py", "check_hunter.py"]


def lock():
    """Any readable code in the repo (a fresh update) goes into code.enc, then the readable files are removed."""
    present = [f for f in CODE if os.path.exists(f)]
    if not present:
        return
    have = {}
    if os.path.exists("code.enc"):
        with tarfile.open(fileobj=io.BytesIO(F.decrypt(open("code.enc", "rb").read()))) as t:
            have = {m.name: t.extractfile(m).read() for m in t.getmembers()}
    for f in present:
        have[f] = open(f, "rb").read()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in have.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    open("code.enc", "wb").write(F.encrypt(buf.getvalue()))
    for f in present:
        os.remove(f)


def unlock():
    with tarfile.open(fileobj=io.BytesIO(F.decrypt(open("code.enc", "rb").read()))) as t:
        t.extractall(".")


mode = sys.argv[1] if len(sys.argv) > 1 else "agent"
lock()
if mode == "lock":
    print("Code locked.")
    sys.exit(0)
unlock()
out, code = io.StringIO(), 0
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
    try:
        runpy.run_path("check_hunter.py" if mode == "hunter" else "agent.py", run_name="__main__")
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (1 if e.code else 0)
    except Exception:
        import traceback
        traceback.print_exc()
        code = 1
for f in CODE:
    if os.path.exists(f):
        os.remove(f)
os.makedirs("logs", exist_ok=True)
stamp = datetime.datetime.utcnow().strftime("%Y-%m-%d-%H%M")
open(f"logs/{stamp}-{mode}.log.enc", "wb").write(F.encrypt(out.getvalue().encode()))
for old in sorted(glob.glob("logs/*.log.enc"))[:-30]:
    os.remove(old)
print(f"Run finished ({'ok' if code == 0 else 'problem, exit ' + str(code)}). Details are in the encrypted log.")
sys.exit(code)
