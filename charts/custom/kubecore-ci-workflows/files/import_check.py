"""Import check of a step image (PRD 2649 F-76). Run by ml-ci-build INSIDE the step image it just built, before the
image is recorded for any run: `python -c <this file>` in the image's working folder, the same place the platform
starts the step with `python -m app.entry`.

It runs the step's module as a run does (runpy, as `python -m`), under a name that is not `__main__`, so its
`if __name__ == "__main__":` block does not run, and looks up its entry function without calling it. Only what the
module imports when it loads is checked: an import inside main() is not. Top-level code does run, without the run's
context and with Python's sockets refusing to connect (a subprocess or a C library can still reach the network), in
a child process stopped after KAOS_CHECK_TIMEOUT seconds.

Fails the build (exit 1, the line kept as the container's last message) only for what fails the step at every run:
a module the image does not have (`No module named 'pandas'`), a syntax error, no app/entry.py, a `main` that is
not a function. Anything else that goes wrong while importing (another ImportError such as a shared library the
machine provides or `cannot import name`, top-level code that needs the run, a hang, a crash) is a warning: the
build goes on.

Standard library only, Python 3.7 or newer (subprocess.DEVNULL, os.set_blocking, pass_fds; 3.6 ends 2021): it runs with whatever Python the step image has.
"""
import json
import os
import re
import subprocess
import sys
import time

MODULE = os.environ.get("KAOS_CHECK_MODULE") or "app.entry"
ENTRY = os.environ.get("KAOS_CHECK_ENTRY") or "main"
STEP = os.environ.get("KAOS_CHECK_STEP") or "?"
FOLDER = os.environ.get("KAOS_CHECK_PATH") or "steps/" + STEP.replace("-", "_")
TIMEOUT = int(os.environ.get("KAOS_CHECK_TIMEOUT") or "60")
MESSAGE_FILE = os.environ.get("KAOS_TERMINATION_LOG") or "/dev/termination-log"

# The module a package installs is not always the package's name: what to add for the common ones.
PACKAGE_OF = {
    "yaml": "PyYAML", "sklearn": "scikit-learn", "cv2": "opencv-python-headless", "PIL": "Pillow",
    "skimage": "scikit-image", "bs4": "beautifulsoup4", "dateutil": "python-dateutil", "dotenv": "python-dotenv",
    "jwt": "PyJWT", "attr": "attrs", "Crypto": "pycryptodome", "OpenSSL": "pyOpenSSL", "git": "GitPython",
    "fitz": "PyMuPDF", "docx": "python-docx", "pptx": "python-pptx", "serial": "pyserial", "magic": "python-magic",
}

# Run in the child: the import itself, the way a run starts the step. `python -m app.entry` runs the file as
# `__main__`, not as `app.entry`; runpy.run_module does the same under another name, so a module that imports
# app.entry back gets a fresh copy exactly as in a run, and the `if __name__ == "__main__":` block does not run.
# The verdict goes to a pipe of its own (argv[3]), never through the output, and the child ends at once after it:
# a thread the module started cannot keep it alive, and output without a final newline cannot hide it.
CHILD = r"""
import importlib.util, json, os, runpy, socket, sys, traceback

module, entry, fd = sys.argv[1], sys.argv[2], int(sys.argv[3])
os.set_inheritable(fd, False)
top = module.split(".")[0]


def _network_off(*args, **kwargs):
    raise OSError("network is off during the import check")


socket.socket.connect = _network_off
socket.socket.connect_ex = _network_off
socket.create_connection = _network_off
socket.getaddrinfo = _network_off

cwd = os.getcwd()
# `python -m app.entry` has no arguments: argv is the module's file alone.
sys.argv = [os.path.join(cwd, *module.split(".")) + ".py"]


def where(exc):
    # The step's own line that led to the error: `app/entry.py line 2: import mlflow.sklearn`.
    own = [f for f in traceback.extract_tb(exc.__traceback__)
           if f.filename and os.path.abspath(f.filename).startswith(os.path.join(cwd, top) + os.sep)]
    if not own:
        return ""
    f = own[-1]
    text = "%s line %s" % (os.path.relpath(f.filename, cwd), f.lineno)
    return text + (": " + f.line.strip() if f.line else "")


def emit(**result):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.write("\n")
            stream.flush()
        except Exception:
            pass
    for key in ("error", "where"):
        if key in result:
            result[key] = str(result[key])[:1500]
    os.write(fd, json.dumps(result).encode("utf-8"))
    os.close(fd)
    os._exit(0)


try:
    try:
        spec = importlib.util.find_spec(module)
        missing = module
    except ModuleNotFoundError as exc:
        if not exc.name or not (module == exc.name or module.startswith(exc.name + ".")):
            raise
        spec, missing = None, exc.name
    if spec is None:
        emit(verdict="fail", kind="no-entry", error="No module named '%s'" % missing)
    found = runpy.run_module(module, run_name="__kaos_import_check__", alter_sys=True)
except SyntaxError as exc:
    path = os.path.relpath(exc.filename, cwd) if exc.filename else module
    emit(verdict="fail", kind="syntax", error="SyntaxError in %s line %s: %s" % (path, exc.lineno, exc.msg))
except ModuleNotFoundError as exc:
    emit(verdict="fail", kind="import", error=str(exc), missing=exc.name or "",
         own=(exc.name or "").split(".")[0] == top, where=where(exc))
except BaseException as exc:  # noqa: B036 - top-level code may raise anything, SystemExit included
    # Any other ImportError (a shared library the machine provides, `cannot import name`, a module partly
    # initialized) can depend on the machine or the run: it is not the build's to judge.
    emit(verdict="warn", error="%s: %s" % (type(exc).__name__, exc), where=where(exc))
else:
    fn = found.get(entry)
    if fn is None:
        emit(verdict="ok", entry="")
    elif not callable(fn):
        emit(verdict="fail", kind="entry", error="%s.%s is not a function" % (module, entry))
    else:
        emit(verdict="ok", entry=entry)
"""


def wanted_module(missing, where):
    """The module the step's own line asks for, when it is inside the missing one: for `import google.cloud.storage`
    Python names only `google` when nothing of it is there, and the package to add is the one for the whole name."""
    line = where.split(": ", 1)[1] if ": " in where else ""
    for name in re.findall(r"(?:^|\s)(?:from|import)\s+([\w.]+)", line):
        if name == missing or name.startswith(missing + "."):
            return name
    return missing


def cut(name, n=60):
    """A name short enough for the one-line message."""
    return name if len(name) <= n else name[:n - 3] + "..."


def hint_for(missing):
    """What to add for a module the image lacks."""
    top = missing.split(".")[0]
    if top in PACKAGE_OF:
        return "Add %s to" % PACKAGE_OF[top]
    if "." in missing:
        return "Add the package for %s to" % cut(missing)
    return "Add %s to" % cut(missing)


def fail(line, detail=""):
    """The one line the build records as the step's message (the run report and the console show it whole: the
    step, what is missing and what to add, well under 300 characters), then the detail on a log line of its own."""
    print(line, flush=True)
    if detail:
        print("import check: step %s: detail: %s" % (STEP, detail), flush=True)
    try:
        with open(MESSAGE_FILE, "w") as f:
            f.write(line[:3500])
    except OSError:
        pass
    sys.exit(1)


def warn(text):
    print("import check: step %s: warning: %s The build goes on; the step may still fail when it runs."
          % (STEP, text), flush=True)


def run_child():
    """Start the child with its output going straight to the log; return (verdict or None, exit code, timed out)."""
    r, w = os.pipe()
    try:
        proc = subprocess.Popen([sys.executable or "python", "-c", CHILD, MODULE, ENTRY, str(w)],
                                stdin=subprocess.DEVNULL, pass_fds=(w,))
    finally:
        os.close(w)
    timed_out = False
    try:
        proc.wait(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        proc.wait()
    os.set_blocking(r, False)   # a process the module forked may still hold the pipe: read what is there
    data = b""
    while True:
        try:
            chunk = os.read(r, 65536)
        except BlockingIOError:
            break
        if not chunk:
            break
        data += chunk
    os.close(r)
    try:
        result = json.loads(data.decode("utf-8")) if data else None
    except ValueError:
        result = None
    return result, proc.returncode, timed_out


def main():
    head = "Step %s cannot start: " % STEP
    started = time.time()
    result, code, timed_out = run_child()
    if result is None:
        if timed_out:
            warn("importing %s did not finish in %s s, so it was stopped." % (MODULE, TIMEOUT))
        else:
            warn("importing %s ended with exit code %s and no answer." % (MODULE, code))
        return
    verdict, error = result["verdict"], result.get("error", "")
    at = " (%s)" % result["where"] if result.get("where") else ""
    if verdict == "ok":
        found = ("entry %s found" % result["entry"]) if result["entry"] else "no %s() in it, which is allowed" % ENTRY
        print("import check: step %s: %s imports, %s (%.1f s)" % (STEP, MODULE, found, time.time() - started),
              flush=True)
    elif verdict == "warn":
        warn("importing %s raised %s%s. The check runs without the run's context and with Python's network off."
             % (MODULE, error, at))
    elif result["kind"] == "no-entry":
        fail(head + "no app/entry.py in the image. Add COPY app/ ./app/ to %s/Dockerfile." % FOLDER, error)
    elif result["kind"] == "syntax":
        fail(head + "%s. Fix the code, then push again." % cut(error, 120))
    elif result["kind"] == "entry":
        fail(head + "%s. The platform starts the step with python -m %s." % (cut(error, 80), MODULE))
    elif result.get("own"):
        path = result["missing"].replace(".", "/") + ".py"
        fail(head + "%s is not in the image. Copy it in %s/Dockerfile." % (cut(path), FOLDER), error + at)
    else:
        missing = result.get("missing") or ""
        fail(head + "no module '%s'. %s %s dependencies." % (cut(missing), hint_for(wanted_module(missing, result.get("where") or "")), FOLDER),
             "importing %s: %s%s. Put it in %s/Dockerfile or its requirements file, then push again."
             % (MODULE, error, at, FOLDER))

main()
