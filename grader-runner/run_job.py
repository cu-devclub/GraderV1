"""Grade one submission inside the sandbox.

The trusted parent reads the answer key and is the only writer of result.json. Student code
runs in a child process that gets the testcases over stdin and reports back over stdout.
"""
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from contextlib import redirect_stdout

WORK = os.path.abspath(os.environ.get("WORK_DIR", "/work"))
RESULT = os.path.join(WORK, "result.json")
JOB = os.path.join(WORK, "job.json")
TERMINATED = "Runner terminated before finishing"
REPORT_LIMIT = 1024 * 1024


def failure(message):
    return {"err": True, "data": None, "error": message}


def describe(error):
    return f"{type(error).__name__}: {str(error)[:200]}"


def write_result(result):
    payload = json.dumps(result)
    # student code can write to WORK, so never follow whatever already sits at result.json
    if os.path.isdir(RESULT) and not os.path.islink(RESULT):
        shutil.rmtree(RESULT)
    fd, tmp = tempfile.mkstemp(dir=WORK, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(payload)
    os.chmod(tmp, 0o644)
    os.replace(tmp, RESULT)


def work_path(name):
    if not isinstance(name, str) or name in ("", ".", "..") or os.path.basename(name) != name:
        raise ValueError("manifest entries must be plain filenames")
    return os.path.join(WORK, name)


# ---------------------------------------------------------------- child (untrusted)

def child_main():
    request = json.loads(sys.stdin.read())

    # keep a private handle for the report, then detach the standard streams student code sees
    report = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    del sys.argv[1:]

    try:
        # grader prints exceptions raised by student code, keep them off the container log
        with redirect_stdout(io.StringIO()):
            from grader import grade

            # warm the libs students use, a cold import would eat the per-testcase timeout
            import matplotlib.pyplot  # noqa: F401  (also loads numpy)

            err, data = grade(
                None,  # the question file is never needed once Qinfo is given
                request["submission"],
                addfile=request["addfiles"],
                validate=False,
                check_keyword=request["check_keyword"],
                timeout=request["timeout"],
                Qinfo=request["qinfo"],
                protectWrite=False,
            )
        outcome = failure(str(data)[:300]) if err else {"err": False, "data": data, "error": None}
    except BaseException as e:  # includes SystemExit raised by student code
        outcome = failure(describe(e))

    report.write("\n" + json.dumps(outcome) + "\n")
    report.flush()


# ---------------------------------------------------------------- parent (trusted)

def harden_parent():
    # as PID 1 only signals with a handler get through, so drop Python's SIGINT handler
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    if sys.platform == "linux":
        import ctypes

        # PR_SET_DUMPABLE=0: the same-uid child cannot read our memory or fds through /proc
        ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)


def kill_leftovers(child_pid):
    """Stop anything student code left running, so it cannot touch result.json afterwards."""
    if os.name != "posix":
        return
    try:
        if os.getpid() == 1:
            os.kill(-1, signal.SIGKILL)  # every other process in the container
        else:
            os.killpg(child_pid, signal.SIGKILL)
    except OSError:
        pass


def run_child(request, scratch):
    env = {k: v for k, v in os.environ.items() if k != "WORK_DIR"}
    child = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--child"],
        cwd=scratch,  # relative paths used by student code land here
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    report = bytearray()

    def drain():
        while chunk := child.stdout.read1(65536):
            report.extend(chunk)
            del report[:-REPORT_LIMIT]

    # a thread, because a process forked by student code could hold the pipe open forever
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        child.stdin.write(json.dumps(request).encode("utf-8"))
        child.stdin.close()
    except OSError:
        pass
    child.wait()
    kill_leftovers(child.pid)
    reader.join(5)
    return child.returncode, bytes(report)


def read_report(returncode, report, qinfo):
    """Turn what the child said into a result. Nothing from the child is passed through unchecked."""
    try:
        outcome = json.loads(report.strip().splitlines()[-1])
        if returncode != 0:
            return failure(TERMINATED)
        if outcome["err"] is not False:
            return failure(str(outcome["error"])[:300])
        data = outcome["data"]
        points = qinfo["Points"]
        if len(data) != len(sum(qinfo["Testcase"], [])):
            return failure(TERMINATED)
        for i, (cor, maximum) in enumerate(data):
            if maximum != points[i] or cor not in (0, points[i]):
                return failure(TERMINATED)
    except (ValueError, LookupError, TypeError):
        return failure(TERMINATED)
    return {"err": False, "data": data, "error": None}


def run(scratch):
    # imported here so a broken import still ends up in result.json
    from grader import QinfoGenerate

    with open(JOB, "r", encoding="utf-8") as f:
        job = json.load(f)

    source = work_path(job["source"])
    submission = work_path(job["submission"])
    names = job.get("addfiles") or []
    addfiles = [work_path(name) for name in names]

    # the answer key and the manifest must not be reachable under any other name
    secrets = [source, JOB]
    if any(os.path.islink(path) for path in secrets):
        raise ValueError("source and job.json must be regular files")
    for path in [submission, *addfiles]:
        if any(path == s or (os.path.exists(path) and os.path.samefile(path, s)) for s in secrets if os.path.exists(s)):
            raise ValueError("submission and addfiles must differ from source and job.json")

    # the child works on copies of the additional files
    copies = [os.path.join(scratch, name) for name in names]
    for original, copy in zip(addfiles, copies):
        if os.path.isfile(original):
            shutil.copyfile(original, copy)

    qinfo = QinfoGenerate(source, addfile=copies)
    request = {
        "qinfo": qinfo,
        "submission": submission,
        "addfiles": copies,
        "check_keyword": job.get("check_keyword", "ok"),
        "timeout": job.get("timeout", 2),
    }

    # WORK stays visible to the child by absolute path, so take the key out of it first.
    # A failure here raises, and student code never starts.
    for path in secrets:
        os.remove(path)

    work_mode = stat.S_IMODE(os.stat(WORK).st_mode)
    returncode, report = run_child(request, scratch)
    try:
        os.chmod(WORK, work_mode)  # student code may have locked us out
    except OSError:
        pass
    return read_report(returncode, report, qinfo)


def main():
    harden_parent()
    # placeholder survives a hard kill (segfault, OOM, container timeout)
    write_result(failure(TERMINATED))
    try:
        with tempfile.TemporaryDirectory(prefix="job-", ignore_cleanup_errors=True) as scratch:
            with redirect_stdout(io.StringIO()):
                result = run(scratch)
            write_result(result)
    except BaseException as e:
        write_result(failure(describe(e)))


if __name__ == "__main__":
    if sys.argv[1:] == ["--child"]:
        child_main()
    else:
        main()
    # threads left behind by student code must not keep the container alive
    os._exit(0)
