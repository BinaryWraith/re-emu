"""Every script parses, and the preload library builds without a warning."""
import ast
import glob
import os
import re
import shutil
import subprocess

import pytest

from conftest import BIN, LIB, PRELOAD_FLAGS, PRELOAD_SRC, REPO, need


def first_line(path):
    with open(path, errors="replace") as f:
        return f.readline()


SCRIPTS = sorted(p for p in glob.glob(os.path.join(BIN, "*")) + glob.glob(os.path.join(LIB, "*.sh"))
                 + glob.glob(os.path.join(LIB, "*.py")) + [os.path.join(REPO, "install.sh")]
                 if os.path.isfile(p))         # not a __pycache__ left in bin/
BASH = [p for p in SCRIPTS if "bash" in first_line(p) or p.endswith(".sh")]
PYTHON = [p for p in SCRIPTS if "python" in first_line(p) or p.endswith(".py")]


def rel(p):
    return os.path.relpath(p, REPO)


def test_every_script_is_one_or_the_other():
    assert sorted(BASH + PYTHON) == SCRIPTS


@pytest.mark.parametrize("path", BASH, ids=rel)
def test_bash_parses(path):
    r = subprocess.run(["bash", "-n", path], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("path", PYTHON, ids=rel)
def test_python_parses(path):
    ast.parse(open(path).read(), path)


def heredocs(path):
    """The Python programs bin/re-emu carries inline (<<'PY' ... PY)."""
    out, cur, start = [], None, 0
    for no, line in enumerate(open(path), 1):
        if cur is None:
            if re.search(r"<<'PY'", line):
                cur, start = [], no
        elif line.rstrip("\n") == "PY":
            out.append((start, "".join(cur)))
            cur = None
        else:
            cur.append(line)
    return out


def test_inline_python_parses():
    path = os.path.join(BIN, "re-emu")
    found = heredocs(path)
    assert len(found) >= 6                  # the ELF reader, tidy, the relays ...
    for line, text in found:
        try:
            ast.parse(text)
        except SyntaxError as e:
            raise AssertionError("bin/re-emu, the Python starting at line %d: %s" % (line, e))


@pytest.mark.parametrize("path", BASH, ids=rel)
def test_shellcheck_errors(path):
    """Only what shellcheck calls an error: the scripts were not written to
    its style, and its warnings would be noise."""
    need("shellcheck")
    r = subprocess.run(["shellcheck", "-S", "error", path], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


@pytest.mark.parametrize("extra", [[], ["-DRE_EMU_MALLOC_GUARD"]], ids=["plain", "malloc-guard"])
def test_preload_builds_without_warnings(tmp_path, extra):
    need("clang", "ld.lld")
    r = subprocess.run(["clang", *PRELOAD_FLAGS, "-Wall", "-Wextra", "-Werror", *extra,
                        "-o", str(tmp_path / "p.so"), PRELOAD_SRC], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_installer_copies_every_support_file():
    """install.sh names lib/'s files one by one: a new one left out would be
    missing from every installation, and bin/re-emu would say so only when
    the option that needs it is used."""
    text = open(os.path.join(REPO, "install.sh")).read()
    named = set(re.findall(r"\$HERE/lib/([A-Za-z0-9_.-]+)", text))
    there = {n for n in os.listdir(LIB) if os.path.isfile(os.path.join(LIB, n))}
    assert named == there


def test_help_text_prints():
    r = subprocess.run(["bash", os.path.join(BIN, "re-emu"), "--help"], capture_output=True, text=True,
                       env=dict(os.environ, RE_ROOT="/nonexistent"))
    assert r.returncode == 0
    assert "--expose" in r.stdout and "--malloc-guard" in r.stdout
    assert shutil.which("bash")
