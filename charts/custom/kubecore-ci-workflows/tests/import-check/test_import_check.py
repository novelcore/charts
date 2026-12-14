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
    assert "Add pandas_not_in_this_image_xyz to the dependencies of steps/register" in r.stdout
    # the line the build shows as the failed step's message
    assert message(tmp_path).startswith("Step register cannot start: ")
    assert "No module named 'pandas_not_in_this_image_xyz'" in message(tmp_path)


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


def test_known_module_names_its_package(tmp_path):
    make_app(tmp_path, "import sklearn_missing_alias_test\n")
    r = check(tmp_path)
    assert r.returncode == 1
    # an unknown module is its own package name
    assert "Add sklearn_missing_alias_test to" in r.stdout


def test_pip_name_of_a_known_module(tmp_path):
    # the module `yaml` is the package PyYAML: the hint names what to add, not the module
    make_app(tmp_path, "import yaml\n")
    env_has_yaml = subprocess.run([sys.executable, "-c", "import yaml"], stderr=subprocess.DEVNULL).returncode == 0
    if env_has_yaml:
        pytest.skip("this interpreter has PyYAML: the case needs an image without it")
    r = check(tmp_path)
    assert "Add PyYAML to" in r.stdout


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


def test_cannot_import_name_fails(tmp_path):
    # a library of another version than the code expects
    make_app(tmp_path, "from json import no_such_name_xyz\n")
    r = check(tmp_path)
    assert r.returncode == 1, r.stdout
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
