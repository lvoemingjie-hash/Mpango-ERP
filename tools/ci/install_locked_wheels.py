"""Install the approved CPython 3.12 Linux CI environment from backend/."""

import ctypes
import errno
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit, unquote
from pip._vendor.packaging.markers import Marker, default_environment
from pip._vendor.packaging.tags import sys_tags, cpython_tags, compatible_tags
from pip._vendor.packaging.utils import canonicalize_name as norm, parse_wheel_filename
from pip._vendor.packaging.version import Version
from pip._vendor.packaging.specifiers import SpecifierSet

start = time.monotonic()


def emit(phase, **data):
    print(json.dumps(dict(phase=phase, ms=int((time.monotonic() - start) * 1000), **data)), flush=True)


class Refusal(Exception):
    pass


def need(ok, code):
    if not ok:
        raise Refusal(code)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def sources():
    lock = Path("poetry.lock").read_bytes()
    need(sha(lock) == "59fb28bb025f33292c6877426d287112fc9a6817119b846644ec6edd7588fb8a", "LOCK_DRIFT")
    need(
        sha(Path("pyproject.toml").read_bytes())
        == "7338eb027f1ac1e0137bb86f317f95df971eda349a8489841a758c9ce227c42e",
        "PROJECT_DRIFT",
    )
    return lock


def applies(p, target):
    m = p.get("markers", {})
    for g in set(p["groups"]) & {"main", "dev", "test"}:
        expr = m.get(g) if isinstance(m, dict) else m
        if expr is None or Marker(expr).evaluate(target):
            return True
    return False


def resolve(lock, target):
    chosen = {}
    for p in tomllib.loads(lock.decode())["package"]:
        need(not p["optional"], "OPTIONAL")
        if not applies(p, target):
            continue
        n = norm(p["name"])
        need(n not in chosen and n != "pip", "DUPLICATE_LOCK")
        chosen[n] = p
    pairs = "".join(n + "==" + chosen[n]["version"] + "\n" for n in sorted(chosen))
    need(
        len(chosen) == 116
        and sha(pairs.encode()) == "a9846b5b2da436e032020f12666623eaea4f35c4325c4890e977ba9cecc0fd3f",
        "PAIR_SET",
    )
    return chosen


def wheel(p, f, ranks):
    need(re.fullmatch(r"[A-Za-z0-9._+-]+\.whl", f), "WHEEL_ONLY")
    name, version, _, tags = parse_wheel_filename(f)
    need(name == norm(p["name"]) and version == Version(p["version"]), "WHEEL_ID")
    rank = min((ranks[t] for t in tags if t in ranks), default=None)
    if rank is None:
        return None
    hashes = [x["hash"] for x in p["files"] if x["file"] == f]
    need(len(hashes) == 1 and re.fullmatch("sha256:[a-f0-9]{64}", hashes[0]), "NOT_LOCKED")
    if name == "botocore":
        need(
            (f, hashes[0])
            == (
                "botocore-1.42.43-py3-none-any.whl",
                "sha256:1c0e30f62e274978ac3bcab253e3a859febea634b72b5e343589db7d17f83cd6",
            ),
            "BOTOCORE",
        )
    return rank, hashes[0]


def validate(rows, plan, ranks):
    checked = {}
    for n, v, f, h in rows:
        need(n in plan and v == plan[n]["version"], "UNEXPECTED_PAIR")
        need(n not in checked, "DUPLICATE")
        spec = wheel(plan[n], f, ranks)
        need(spec is not None, "PLATFORM")
        need(h == spec[1], "DIGEST")
        checked[n] = (f, h)
    need(checked.keys() == plan.keys(), "MISSING")
    return checked


def preferred(p, ranks):
    options = []
    for row in p["files"]:
        f = row["file"]
        if not f.endswith(".whl"):
            continue
        item = wheel(p, f, ranks)
        if item:
            options.append((item[0], f, item[1]))
    need(options, "NO_WHEEL")
    return min(options)[1:]


def reference(plan):
    # Derive a comparison only. Never use this ranking for actual selection.
    ps = []
    for minor in range(39, 4, -1):
        ps.append("manylinux_2_%d_x86_64" % minor)
        if minor in (17, 12, 5):
            ps.append("manylinux" + {17: "2014", 12: "2010", 5: "1"}[minor] + "_x86_64")
    ps.append("linux_x86_64")
    ranks = {
        t: i
        for i, t in enumerate(
            [*cpython_tags((3, 12), ["cp312"], ps), *compatible_tags((3, 12), "cp312", ps)]
        )
    }
    ref = {n: preferred(p, ranks) for n, p in plan.items()}
    text = "".join("\t".join([n, plan[n]["version"], *ref[n]]) + "\n" for n in sorted(ref))
    need(
        sha(text.encode()) == "9bba4c1b4f12796cca76ddbbcfef54b6da67e1b176500b32dff69655e63d4f0d",
        "REFERENCE_UNKNOWN",
    )
    return ref


def official(url, f):
    u = urlsplit(url)
    need(
        u.scheme == "https"
        and u.netloc == "files.pythonhosted.org"
        and not u.query
        and not u.fragment
        and re.fullmatch("/packages/[a-zA-Z0-9._%+/-]+", u.path)
        and unquote(u.path.rsplit("/", 1)[1]) == f
        and ".." not in u.path.split("/"),
        "FILE_ORIGIN",
    )
    return u.path


def fetch(n, p, choice, dest, tls):
    f, h = choice

    def get(host, path, accept):
        conn = http.client.HTTPSConnection(host, context=tls, timeout=120)
        try:
            conn.request("GET", path, headers={"Accept": accept})
            res = conn.getresponse()
            need(res.status == 200, "HTTP_" + str(res.status // 100) + "XX")
            if host == "pypi.org":
                need(res.headers.get_content_type() == accept, "INDEX_TYPE")
                return json.load(res)["files"]
            with (dest / f).open("xb") as out:
                while chunk := res.read(131072):
                    out.write(chunk)
        finally:
            conn.close()

    entries = get("pypi.org", "/simple/" + n + "/", "application/vnd.pypi.simple.v1+json")
    rows = [e for e in entries if e["filename"] == f]
    need(len(rows) == 1, "INDEX_ITEM")
    row = rows[0]
    need(
        row.get("yanked", False) is False and "sha256:" + row["hashes"]["sha256"] == h,
        "INDEX_HASH_OR_YANK",
    )
    need(
        SpecifierSet(row.get("requires-python") or "").contains(platform.python_version()),
        "REQUIRES_PYTHON",
    )
    get("files.pythonhosted.org", official(row["url"], f), "application/octet-stream")
    need(filehash(dest / f) == h, "DIGEST")


def filehash(path):
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def audit(dest, plan, ranks, selected):
    rows = []
    for path in dest.iterdir():
        need(path.is_file() and not path.is_symlink() and path.suffix == ".whl", "WHEEL_ONLY")
        n, v, _, _ = parse_wheel_filename(path.name)
        rows.append((n, str(v), path.name, filehash(path)))
    need(validate(rows, plan, ranks) == selected, "FILE_SET")


def environment(rows, expected, pip_version=None):
    actual = {}
    for key, v in rows:
        n = norm(key)
        need(n not in actual, "DUPLICATE_INSTALLED")
        actual[n] = v
    pip = actual.pop("pip", None)
    need(pip and (pip_version is None or pip_version == pip), "PIP_DRIFT")
    need(actual == expected, "INSTALLED_SET")
    return pip


def no_changes(raw):
    lines = [s.strip() for s in raw.splitlines() if s.strip()]
    need(
        lines == [b"Installing dependencies from lock file", b"No dependencies to install or update"],
        "POETRY_NOT_PROVEN_NOOP",
    )


def check_rc(rc):
    if rc:
        raise SystemExit(rc if rc > 0 else 128 - rc)


# No network on subprocess paths. Linux filter applies only to the child
# and descendants; no privilege escalation or machine-wide changes.
def offline_child():
    lib = ctypes.CDLL("libseccomp.so.2")
    ptr = ctypes.c_void_p
    lib.seccomp_init.restype = ptr
    ctx = lib.seccomp_init(0x7FFF0000)
    if not ctx:
        raise RuntimeError()
    for name in (b"connect", b"sendto", b"sendmsg", b"sendmmsg", b"io_uring_setup"):
        nr = lib.seccomp_syscall_resolve_name(name)
        if nr < 0 or lib.seccomp_rule_add(ptr(ctx), 0x50000 | errno.EPERM, nr, 0):
            raise RuntimeError()
    if lib.seccomp_load(ptr(ctx)):
        raise RuntimeError()
    lib.seccomp_release(ptr(ctx))


def handoff(envs):
    # Only the verified project search path is needed by subsequent poetry run steps.
    target = Path(os.environ["GITHUB_ENV"])
    need(
        target.is_absolute() and envs.is_absolute() and str(envs).splitlines() == [str(envs)],
        "HANDOFF_PATH",
    )
    with target.open("a", encoding="utf-8") as stream:
        stream.write(f"POETRY_VIRTUALENVS_PATH={envs}\n")


def main():
    need(
        sys.implementation.name == "cpython"
        and sys.version_info[:2] == (3, 12)
        and sys.platform == "linux"
        and platform.machine() == "x86_64"
        and sys.maxsize > 2**32,
        "PLATFORM",
    )
    root = Path(tempfile.mkdtemp(dir=os.environ["RUNNER_TEMP"]))
    dest = root / "wheels"
    dest.mkdir(mode=0o700)
    need(not list(dest.iterdir()) and not Path(".venv").exists(), "NOT_COLD")
    px = shutil.which("poetry")
    need(px and Path(px).is_absolute(), "POETRY_PATH")
    need(
        os.environ.get("POETRY_REQUESTS_TIMEOUT") == "120"
        and os.environ.get("POETRY_REQUESTS_MAX_RETRIES") == "2",
        "DOWNLOAD_ENV",
    )
    env = dict(
        HOME=str(root),
        PATH=os.environ["PATH"],
        TMPDIR=str(root),
        LANG="C.UTF-8",
        POETRY_CACHE_DIR=str(root / "cache"),
        POETRY_VIRTUALENVS_PATH=str(root / "envs"),
        PIP_CONFIG_FILE=os.devnull,
        PIP_NO_INDEX="1",
        PIP_NO_CACHE_DIR="1",
        PIP_DISABLE_PIP_VERSION_CHECK="1",
        POETRY_REQUESTS_TIMEOUT=os.environ["POETRY_REQUESTS_TIMEOUT"],
        POETRY_REQUESTS_MAX_RETRIES=os.environ["POETRY_REQUESTS_MAX_RETRIES"],
    )

    def step(phase, args):
        emit(phase, event="start")
        result = subprocess.run(
            args,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            close_fds=True,
            preexec_fn=offline_child,
        )
        emit(phase, event="end", rc=result.returncode)
        check_rc(result.returncode)
        return result.stdout

    lock = sources()
    need(step("tool_version", [px, "--version"]).strip() == b"Poetry (version 2.2.1)", "POETRY_VERSION")
    step("lock", [px, "check", "--lock"])
    step("select", [px, "env", "use", sys.executable])

    def interpreter():
        exe = Path(step("env_path", [px, "env", "info", "--executable"]).decode().strip())
        need(exe.is_absolute() and exe.parent.resolve().parent.parent == root / "envs", "WRONG_VENV")
        return exe

    py = interpreter()

    def snapshot(phase, expected, tool=None):
        sources()
        script = (
            "import importlib.metadata as m,json,sys;print(json.dumps([sys.prefix,sys.version,"
            '[[p.metadata["Name"],p.version] for p in m.distributions()]]))'
        )
        prefix, version, rows = json.loads(step(phase, [py, "-I", "-c", script]))
        need(
            Path(prefix).resolve() == py.parent.parent.resolve() and version == sys.version,
            "ENV_CHANGED",
        )
        return environment(rows, expected, tool)

    tool = snapshot("new_env", {})
    need(re.fullmatch("[0-9.]+", tool), "PIP_VERSION")
    emit("tool", pip=tool, python=platform.python_version(), poetry="2.2.1")
    plan = resolve(lock, default_environment())
    versions = {n: p["version"] for n, p in plan.items()}
    ref = reference(plan)
    ranks = {t: i for i, t in enumerate(sys_tags())}
    selected = {n: preferred(p, ranks) for n, p in plan.items()}
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cafile="/etc/ssl/certs/ca-certificates.crt")
    emit("fetch", event="start", count=len(plan))
    for i, n in enumerate(sorted(plan), 1):
        f, h = selected[n]
        if ref[n] != selected[n]:
            emit("r6_difference", prior=ref[n][0], prior_hash=ref[n][1], file=f, digest=h)
        emit("fetch", event="begin_file", file=f, index=i)
        fetch(n, plan[n], selected[n], dest, tls)
        emit("fetch", event="verified", file=f, digest=h, index=i)
    audit(dest, plan, ranks, selected)
    req = root / "locked.txt"
    req.write_text(
        "".join(n + "==" + versions[n] + " --hash=" + selected[n][1] + "\n" for n in sorted(plan))
    )
    snapshot("before_pip", {}, tool)
    step(
        "wheel_install",
        [
            py,
            "-I",
            "-m",
            "pip",
            "--isolated",
            "--disable-pip-version-check",
            "--no-cache-dir",
            "install",
            "--no-index",
            "--no-deps",
            "--only-binary=:all:",
            "--require-hashes",
            "--find-links",
            dest,
            "-r",
            req,
        ],
    )
    snapshot("after_pip", versions, tool)
    audit(dest, plan, ranks, selected)
    need(interpreter() == py, "WRONG_VENV")
    no_changes(step("poetry_close", [px, "install", "--no-interaction", "--no-ansi"]))
    need(interpreter() == py, "WRONG_VENV")
    snapshot("after_poetry", versions, tool)
    step("pip_check", [px, "run", "pip", "check"])
    snapshot("final", versions, tool)
    audit(dest, plan, ranks, selected)
    handoff(root / "envs")
    emit("complete", count=len(plan), pip=tool, rc=0)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        emit("stop", category=str(e) if isinstance(e, Refusal) else type(e).__name__, rc=1)
        sys.exit(1)
