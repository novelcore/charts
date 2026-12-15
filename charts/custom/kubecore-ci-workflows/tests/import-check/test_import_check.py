"""files/import_check.py (PRD 2649 F-76): after a step image is built, import the step's code inside it.

The script is run here exactly as the build runs it: `python -c <script>` with the step folder's image WORKDIR as
the working directory and the check's settings in the environment. Each test makes a small app in a temporary
folder (the image's /app: an `app/entry.py`), so the interpreter running the tests plays the step image.
"""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SCRIPT = (Path(__file__).resolve().parents[2] / "files" / "import_check.py").read_text()


def make_app(root, entry, extra=None):
    (root / "app").mkdir()
    (root / "app" / "__init__.py").write_text("")
    (root / "app" / "entry.py").write_text(textwrap.dedent(entry))
    for name, text in (extra or {}).items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))
    return root


def check(workdir, step="register", path="steps/register", timeout="60", message_file=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env.update({"KAOS_CHECK_STEP": step, "KAOS_CHECK_PATH": path, "KAOS_CHECK_TIMEOUT": timeout,
                "KAOS_TERMINATION_LOG": str(message_file or (workdir / "termination-log"))})
    return subprocess.run([sys.executable, "-c", SCRIPT], cwd=str(workdir), env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=120)


def message(workdir):
    f = workdir / "termination-log"
    return f.read_text() if f.exists() else ""


# --- the failing case: the image lacks a package the step's code imports -------------------------------------


def test_missing_package_fails_with_step_module_and_package(tmp_path):
    make_app(tmp_path, """
        import json
        import pandas_not_in_this_image_xyz  # the image lacks it

        def main():
            pass
    """)
    r = check(tmp_path)
    assert r.returncode == 1, r.stdout
    assert "Step register cannot start" in r.stdout
    assert "app.entry" in r.stdout
    assert "No module named 'pandas_not_in_this_image_xyz'" in r.stdout
    assert "Add pandas_not_in_this_image_xyz to steps/register dependencies" in r.stdout
    # the line the build shows as the failed step's message
    assert message(tmp_path).startswith("Step register cannot start: ")
    assert "no module 'pandas_not_in_this_image_xyz'" in message(tmp_path)


def test_missing_package_deep_in_a_library_names_the_line_of_the_step(tmp_path):
    # F-75: `import mlflow.sklearn` needs pandas, which the image lacks. The error comes from inside the library;
    # the message names the missing package and the step's own line that led there.
    make_app(tmp_path, """
        import mlflow_like.sklearn

        def main():
            pass
    """, extra={
        "mlflow_like/__init__.py": "",
        "mlflow_like/sklearn.py": "import pandas_not_in_this_image_xyz\n",
    })
    r = check(tmp_path)
    assert r.returncode == 1, r.stdout
    assert "No module named 'pandas_not_in_this_image_xyz'" in r.stdout
    assert "app/entry.py line 2: import mlflow_like.sklearn" in r.stdout


def test_unknown_module_is_named_in_full(tmp_path):
    make_app(tmp_path, "import sklearn_missing_alias_test\n")
    r = check(tmp_path)
    assert r.returncode == 1
    # an unknown top-level module is its own package name
    assert "Add sklearn_missing_alias_test to" in r.stdout


def test_pip_name_of_a_known_module(tmp_path):
    # the module `yaml` is the package PyYAML: the hint names what to add, not the module. A stub `yaml` that
    # raises the error the image would give stands in for an image without PyYAML.
    make_app(tmp_path, "import fake_yaml_user\n", extra={
        "fake_yaml_user.py": "raise ModuleNotFoundError(\"No module named 'yaml'\", name='yaml')\n"})
    r = check(tmp_path)
    assert r.returncode == 1, r.stdout
    assert "Add PyYAML to steps/register dependencies" in r.stdout


def test_syntax_error_fails(tmp_path):
    make_app(tmp_path, "def main(:\n    pass\n")
    r = check(tmp_path)
    assert r.returncode == 1, r.stdout
    assert "Step register cannot start" in r.stdout
    assert "SyntaxError" in r.stdout


def test_no_app_entry_fails(tmp_path):
    (tmp_path / "other.py").write_text("")
    r = check(tmp_path)
    assert r.returncode == 1, r.stdout
    assert "No module named 'app'" in r.stdout
    assert "app/entry.py" in r.stdout


def test_cannot_import_name_only_warns(tmp_path):
    # not a missing package: it can depend on how the module is started, or on the machine (review I-1)
    make_app(tmp_path, "from json import no_such_name_xyz\n")
    r = check(tmp_path)
    assert r.returncode == 0, r.stdout
    assert "warning" in r.stdout.lower()
    assert "cannot import name 'no_such_name_xyz'" in r.stdout


# --- the passing case -----------------------------------------------------------------------------------------


def test_good_step_passes_and_never_calls_main(tmp_path):
    marker = tmp_path / "called"
    make_app(tmp_path, f"""
        import json
        from pathlib import Path

        def main():
            Path({str(marker)!r}).write_text("main ran")

        if __name__ == "__main__":
            main()
    """)
    r = check(tmp_path)
    assert r.returncode == 0, r.stdout
    assert "import check: step register: app.entry imports" in r.stdout
    assert "entry main" in r.stdout
    assert not marker.exists(), "the check must never call the step's entry"
    assert message(tmp_path) == ""


def test_step_without_main_passes(tmp_path):
    # The contract starts `python -m app.entry`; a `main` function is the template's habit, not a rule.
    make_app(tmp_path, "X = 1\n")
    r = check(tmp_path)
    assert r.returncode == 0, r.stdout
    assert "no main()" in r.stdout


def test_main_that_is_not_callable_fails(tmp_path):
    make_app(tmp_path, "main = 3\n")
    r = check(tmp_path)
    assert r.returncode == 1, r.stdout
    assert "main" in r.stdout


# --- what the check does not hold against the step ------------------------------------------------------------


def test_other_error_at_import_is_a_warning(tmp_path):
    # top-level code that needs the run (its context, a server): not a missing package, not the build's to judge
    make_app(tmp_path, "import os\nVALUE = os.environ['KAOS_STEP_CONTEXT_NOT_SET_XYZ']\n")
    r = check(tmp_path)
    assert r.returncode == 0, r.stdout
    assert "warning" in r.stdout.lower()
    assert "KeyError" in r.stdout


def test_network_is_off_during_the_import(tmp_path):
    make_app(tmp_path, """
        import socket
        socket.create_connection(("example.com", 80), timeout=5)
    """)
    r = check(tmp_path)
    assert r.returncode == 0, r.stdout
    assert "network is off" in r.stdout


def test_gpu_driver_library_missing_is_a_warning(tmp_path):
    # The build machine has no GPU: a library that loads the GPU driver on import cannot be judged here.
    make_app(tmp_path, "raise ImportError('libcuda.so.1: cannot open shared object file: No such file or directory')\n")
    r = check(tmp_path)
    assert r.returncode == 0, r.stdout
    assert "warning" in r.stdout.lower()
    assert "libcuda.so.1" in r.stdout


def test_hanging_import_is_cut_at_the_timeout_and_warns(tmp_path):
    make_app(tmp_path, "import time\ntime.sleep(60)\n")
    r = check(tmp_path, timeout="2")
    assert r.returncode == 0, r.stdout
    assert "did not finish in 2 s" in r.stdout


def test_top_level_side_effects_are_allowed(tmp_path):
    make_app(tmp_path, """
        print("loading the step")
        CACHE = {"x": 1}

        def main():
            pass
    """)
    r = check(tmp_path)
    assert r.returncode == 0, r.stdout
    assert "loading the step" in r.stdout


def test_argv_is_the_modules_own(tmp_path):
    # `python -m app.entry` has no arguments; code that parses argv at import sees none here either
    make_app(tmp_path, "import sys\nassert sys.argv[1:] == [], sys.argv\n")
    r = check(tmp_path)
    assert r.returncode == 0, r.stdout
    assert "warning" not in r.stdout.lower()


# --- round 2 (review of charts#268) ---------------------------------------------------------------------------


def test_circular_import_through_the_entry_passes_like_python_m(tmp_path):
    # I-1: `python -m app.entry` runs this fine (the entry is __main__, app.entry is imported once more by helpers).
    make_app(tmp_path, """
        import app.helpers
        VERSION = "1"

        def main():
            pass
    """, extra={"app/helpers.py": "from app.entry import VERSION\n"})
    real = subprocess.run([sys.executable, "-c", "import runpy; runpy.run_module('app.entry', run_name='x')"],
                          cwd=str(tmp_path), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    assert real.returncode == 0, real.stdout
    r = check(tmp_path)
    assert r.returncode == 0, r.stdout
    assert "app.entry imports, entry main found" in r.stdout


def test_missing_shared_library_only_warns(tmp_path):
    # I-1: a library the machine provides (host MPI, a GPU runtime part) is not the build's to judge
    make_app(tmp_path, "raise ImportError('libmpi.so.40: cannot open shared object file: No such file or directory')\n")
    r = check(tmp_path)
    assert r.returncode == 0, r.stdout
    assert "libmpi.so.40" in r.stdout and "warning" in r.stdout.lower()


def test_fail_verdict_survives_output_without_newline(tmp_path):
    # I-2: a progress line with no newline before the failing import
    make_app(tmp_path, "import sys\nsys.stdout.write('loading')\nimport pandas_not_in_this_image_xyz\n")
    r = check(tmp_path)
    assert r.returncode == 1, r.stdout
    assert "No module named 'pandas_not_in_this_image_xyz'" in r.stdout


def test_fail_verdict_survives_a_thread_that_keeps_running(tmp_path):
    # I-2: a non-daemon thread started at import keeps the process alive after the error
    make_app(tmp_path, """
        import threading, time
        threading.Thread(target=time.sleep, args=(30,)).start()
        import pandas_not_in_this_image_xyz
    """)
    r = check(tmp_path, timeout="10")
    assert r.returncode == 1, r.stdout
    assert "No module named 'pandas_not_in_this_image_xyz'" in r.stdout


def test_ok_verdict_with_a_thread_that_keeps_running(tmp_path):
    make_app(tmp_path, """
        import threading, time
        threading.Thread(target=time.sleep, args=(30,)).start()

        def main():
            pass
    """)
    r = check(tmp_path, timeout="10")
    assert r.returncode == 0, r.stdout
    assert "entry main found" in r.stdout


def test_missing_module_of_the_steps_own_code_points_at_the_copy(tmp_path):
    # I-3: never "Add app to the dependencies" (pip install app is an unrelated package)
    make_app(tmp_path, "from app.utils import x\n")
    r = check(tmp_path)
    assert r.returncode == 1, r.stdout
    assert "No module named 'app.utils'" in r.stdout
    assert "Add app " not in r.stdout
    assert "is not in the image" in r.stdout
    assert "steps/register/Dockerfile" in r.stdout


def test_missing_dotted_module_names_it_in_full(tmp_path):
    # I-3: `google.cloud.storage` is not the package `google`
    make_app(tmp_path, "import nsfake_xyz.cloud.storage\n")
    r = check(tmp_path)
    assert r.returncode == 1, r.stdout
    assert "Add the package for nsfake_xyz.cloud.storage to steps/register dependencies" in r.stdout
    assert "Add nsfake_xyz to" not in r.stdout


def test_main_under_the_main_guard_and_lazy_imports_are_not_checked(tmp_path):
    # by design: only what the module imports when it loads
    make_app(tmp_path, """
        def main():
            import pandas_not_in_this_image_xyz
    """)
    r = check(tmp_path)
    assert r.returncode == 0, r.stdout


# --- the failure line is short: the run report and the console show it whole (round 3) -----------------------
# The line the build records as the failed step's message (and prints first) names the step, the missing module
# and what to add, in that order, well under 300 characters; the long detail follows on its own log line.

SHORT = 200


def first_line(r):
    return next(line for line in r.stdout.splitlines() if line.strip())


def assert_short(tmp_path, r):
    msg = message(tmp_path)
    assert msg == first_line(r), (msg, r.stdout)
    assert "\n" not in msg
    assert len(msg) <= SHORT, (len(msg), msg)
    return msg


def test_short_line_for_a_missing_package_f75_shape(tmp_path):
    make_app(tmp_path, """
        import mlflow_like.sklearn  # a long comment that used to push the hint out of the report's 300 characters

        def main():
            pass
    """, extra={"mlflow_like/__init__.py": "", "mlflow_like/sklearn.py": "import pandas_not_in_this_image_xyz\n"})
    r = check(tmp_path, step="hello-world", path="steps/hello_world")
    assert r.returncode == 1, r.stdout
    assert assert_short(tmp_path, r) == ("Step hello-world cannot start: no module 'pandas_not_in_this_image_xyz'. "
                                         "Add pandas_not_in_this_image_xyz to steps/hello_world dependencies.")
    # the detail stays in the log, on a line the report's error grep does not pick
    assert "app/entry.py line 2: import mlflow_like.sklearn" in r.stdout


def test_short_line_names_the_pip_package(tmp_path):
    make_app(tmp_path, "import fake_yaml_user\n", extra={
        "fake_yaml_user.py": "raise ModuleNotFoundError(\"No module named 'yaml'\", name='yaml')\n"})
    r = check(tmp_path)
    assert assert_short(tmp_path, r) == \
        "Step register cannot start: no module 'yaml'. Add PyYAML to steps/register dependencies."


def test_short_line_for_a_dotted_module(tmp_path):
    make_app(tmp_path, "import nsfake_xyz.cloud.storage\n")
    r = check(tmp_path)
    assert assert_short(tmp_path, r) == ("Step register cannot start: no module 'nsfake_xyz'. "
                                         "Add the package for nsfake_xyz.cloud.storage to steps/register dependencies.")


def test_short_line_for_the_steps_own_module(tmp_path):
    make_app(tmp_path, "from app.utils import x\n")
    r = check(tmp_path)
    assert assert_short(tmp_path, r) == \
        "Step register cannot start: app/utils.py is not in the image. Copy it in steps/register/Dockerfile."


def test_short_line_for_no_entry(tmp_path):
    (tmp_path / "other.py").write_text("")
    r = check(tmp_path)
    assert assert_short(tmp_path, r) == \
        "Step register cannot start: no app/entry.py in the image. Add COPY app/ ./app/ to steps/register/Dockerfile."


def test_short_line_for_a_syntax_error(tmp_path):
    make_app(tmp_path, "def main(:\n    pass\n")
    r = check(tmp_path)
    msg = assert_short(tmp_path, r)
    assert msg.startswith("Step register cannot start: SyntaxError in app/entry.py line 1")
    assert msg.endswith(". Fix the code, then push again.")


def test_short_line_for_a_main_that_is_not_callable(tmp_path):
    make_app(tmp_path, "main = 3\n")
    r = check(tmp_path)
    assert assert_short(tmp_path, r).startswith("Step register cannot start: app.entry.main is not a function.")


def test_short_line_is_capped_and_keeps_the_hint(tmp_path):
    long = "m" + "x" * 250
    make_app(tmp_path, "import %s\n" % long)
    r = check(tmp_path)
    msg = assert_short(tmp_path, r)
    assert msg.startswith("Step register cannot start: no module '")
    assert msg.endswith(" to steps/register dependencies.")


def test_detail_line_avoids_the_report_error_words(tmp_path):
    # the run report's "Error lines" and engine-record take the last line with these words: the short line
    make_app(tmp_path, "import pandas_not_in_this_image_xyz\n")
    r = check(tmp_path)
    import re
    hits = [l for l in r.stdout.splitlines()
            if re.search(r"error|fail|exit (code|status)|exception|traceback|fatal|denied|not found|no such|cannot|unable",
                         l, re.I)]
    assert hits == [message(tmp_path)], r.stdout
