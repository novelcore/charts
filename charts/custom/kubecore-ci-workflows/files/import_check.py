"""Import check of a step image (PRD 2649 F-76). Run by ml-ci-build INSIDE the step image it just built, before the
image is recorded for any run: `python -c <this file>` in the image's working folder, the same place the platform
starts the step with `python -m app.entry`.

It imports the step's module and looks up its entry function. It never calls it: the module is imported under its
own name, so its `if __name__ == "__main__":` block does not run. Top-level code does run, with the network off
(Python's sockets refuse to connect) and without the run's context, in a child process stopped after
KAOS_CHECK_TIMEOUT seconds.

Fails the build (exit 1, the line kept as the container's last message) only for what fails the step at every run:
a module the image does not have (`No module named 'pandas'`), a name a library does not have, a syntax error, no
app/entry.py, a `main` that is not a function. Anything else that goes wrong while importing (top-level code that
needs the run, the network, the GPU driver; a hang; a crash) is a warning: the build goes on.

Standard library only, Python 3.6 or newer: it runs with whatever Python the step image has.
"""
import json
import os
import subprocess
import sys
import time

MODULE = os.environ.get("KAOS_CHECK_MODULE") or "app.entry"
ENTRY = os.environ.get("KAOS_CHECK_ENTRY") or "main"
STEP = os.environ.get("KAOS_CHECK_STEP") or "?"
FOLDER = os.environ.get("KAOS_CHECK_PATH") or "steps/" + STEP.replace("-", "_")
TIMEOUT = int(os.environ.get("KAOS_CHECK_TIMEOUT") or "60")
MESSAGE_FILE = os.environ.get("KAOS_TERMINATION_LOG") or "/dev/termination-log"
MARKER = "KAOS_IMPORT_CHECK_RESULT "

# The module a package installs is not always the package's name: what to add for the common ones.
PACKAGE_OF = {
    "yaml": "PyYAML", "sklearn": "scikit-learn", "cv2": "opencv-python-headless", "PIL": "Pillow",
    "skimage": "scikit-image", "bs4": "beautifulsoup4", "dateutil": "python-dateutil", "dotenv": "python-dotenv",
    "jwt": "PyJWT", "attr": "attrs", "Crypto": "pycryptodome", "OpenSSL": "pyOpenSSL", "git": "GitPython",
    "fitz": "PyMuPDF", "docx": "python-docx", "pptx": "python-pptx", "serial": "pyserial", "magic": "python-magic",
}

# Run in the child: the import itself. Prints one result line, MARKER + JSON, after anything the module printed.
CHILD = r'''
import importlib, json, os, re, socket, sys, traceback

def _network_off(*args, **kwargs):
    raise OSError("network is off during the import check")

socket.socket.connect = _network_off
socket.socket.connect_ex = _network_off
socket.create_connection = _network_off
socket.getaddrinfo = _network_off

module, entry, marker = sys.argv[1], sys.argv[2], sys.argv[3]
cwd = os.getcwd()
# `python -m app.entry` has no arguments: argv is the module's file alone.
sys.argv = [os.path.join(cwd, *module.split(".")) + ".py"]


def where(exc):
    """The step's own line that led to the error: `app/entry.py line 2: import mlflow.sklearn`."""
    own = [f for f in traceback.extract_tb(exc.__traceback__)
           if f.filename and os.path.abspath(f.filename).startswith(os.path.join(cwd, module.split(".")[0]) + os.sep)]
    if not own:
        return ""
    f = own[-1]
    text = "%s line %s" % (os.path.relpath(f.filename, cwd), f.lineno)
    return text + (": " + f.line.strip() if f.line else "")


def emit(**result):
    sys.stdout.flush()
    print(marker + json.dumps(result), flush=True)


try:
    mod = importlib.import_module(module)
except SyntaxError as exc:
    path = os.path.relpath(exc.filename, cwd) if exc.filename else module
    emit(verdict="fail", kind="syntax", error="SyntaxError in %s line %s: %s" % (path, exc.lineno, exc.msg))
except ImportError as exc:
    text = str(exc)
    name = getattr(exc, "name", None) or ""
    if re.search(r"lib(cuda|nvidia-[\w-]+)\.so", text):
        # the GPU driver comes with the GPU machine, not the image: the build machine has none
        emit(verdict="warn", error="%s: %s" % (type(exc).__name__, text), where=where(exc))
    elif isinstance(exc, ModuleNotFoundError) and (name == module or module.startswith(name + ".")):
        emit(verdict="fail", kind="no-entry", error=text)
    else:
        emit(verdict="fail", kind="import", error=text, missing=name if isinstance(exc, ModuleNotFoundError) else "",
             where=where(exc))
except BaseException as exc:  # noqa: B036 - top-level code may raise anything, SystemExit included
    emit(verdict="warn", error="%s: %s" % (type(exc).__name__, exc), where=where(exc))
else:
    fn = getattr(mod, entry, None)
    if fn is None:
        emit(verdict="ok", entry="")
    elif not callable(fn):
        emit(verdict="fail", kind="entry", error="%s.%s is not a function" % (module, entry))
    else:
        emit(verdict="ok", entry=entry)
'''


def package_of(module_name):
    top = module_name.split(".")[0]
    return PACKAGE_OF.get(top, top)


def fail(line):
    print(line, flush=True)
    try:
        with open(MESSAGE_FILE, "w") as f:
            f.write(line[:3500])
    except OSError:
        pass
    sys.exit(1)


def warn(text):
    print("import check: step %s: warning: %s The build goes on; the step may still fail when it runs."
          % (STEP, text), flush=True)


def main():
    head = "Step %s cannot start: " % STEP
    started = time.time()
    try:
        proc = subprocess.run([sys.executable or "python", "-c", CHILD, MODULE, ENTRY, MARKER], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        sys.stdout.write((exc.output or b"").decode("utf-8", "replace"))
        warn("importing %s did not finish in %s s, so it was stopped." % (MODULE, TIMEOUT))
        return
    out = proc.stdout.decode("utf-8", "replace")
    result = None
    for line in out.splitlines():
        if line.startswith(MARKER):
            result = json.loads(line[len(MARKER):])
        else:
            print(line)
    if result is None:
        warn("importing %s ended with exit code %s and no answer." % (MODULE, proc.returncode))
        return
    verdict, error = result["verdict"], result.get("error", "")
    at = " (%s)" % result["where"] if result.get("where") else ""
    if verdict == "ok":
        found = ("entry %s found" % result["entry"]) if result["entry"] else "no %s() in it, which is allowed" % ENTRY
        print("import check: step %s: %s imports, %s (%.1f s)" % (STEP, MODULE, found, time.time() - started),
              flush=True)
    elif verdict == "warn":
        warn("importing %s raised %s%s. The check runs without the run's context and with the network off."
             % (MODULE, error, at))
    elif result["kind"] == "no-entry":
        fail(head + "%s: the image has no app/entry.py in its working folder. Copy the step's app/ folder into "
             "the image (COPY app/ ./app/ in %s/Dockerfile), then push again." % (error, FOLDER))
    elif result["kind"] == "syntax":
        fail(head + "%s. Fix the code, then push again." % error)
    elif result["kind"] == "entry":
        fail(head + "%s. The platform starts the step with python -m %s." % (error, MODULE))
    elif result.get("missing"):
        fail(head + "importing %s failed: %s%s. Add %s to the dependencies of %s (its Dockerfile or requirements "
             "file), then push again." % (MODULE, error, at, package_of(result["missing"]), FOLDER))
    else:
        fail(head + "importing %s failed: %s%s. Check the versions of the step's dependencies in %s, then push "
             "again." % (MODULE, error, at, FOLDER))


main()
