"""Disposable integration lab. No external DB, bot tokens, cloud or paid AI."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile

from psycopg.conninfo import conninfo_to_dict

ROOT = Path(__file__).resolve().parents[1]


def isolated_target(url: str) -> str:
    """Reject ambiguous libpq targets before any I/O or config imports."""
    try:
        params = conninfo_to_dict(url)
    except Exception:
        raise ValueError("Invalid local QA database") from None
    if (not set(params) <= {"user", "host", "port", "dbname"} or
            not re.fullmatch(r"(?:qa|e2e)(?:_[a-z0-9_]+)?", params.get("dbname", "")) or
            not re.fullmatch(r"/[a-zA-Z0-9_./-]+", params.get("host", "")) or
            not re.fullmatch("[0-9]{1,5}", params.get("port", "5432")) or
            any(os.getenv(k) for k in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"))):
        raise ValueError("Use a disposable qa_* or e2e_* database on a Unix socket")
    return url


def offline():
    """Allow loopback HTTP for the local app and refuse external Python sockets."""
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    for key in list(os.environ):
        if key.startswith(("SENTRY_", "ADMIN_", "VERCEL_", "EXPO_", "OPENAI_", "TELEGRAM_")):
            del os.environ[key]

    def guard(event, args):
        if event == "socket.connect":
            sock, addr = args
            if sock.family != socket.AF_UNIX and addr[0] not in ("127.0.0.1", "::1"):
                raise PermissionError("External connection refused during QA")
    sys.addaudithook(guard)


def run(*args, **kw):
    return subprocess.run(args, cwd=ROOT, check=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **kw).stdout


def exercise(folder, names, *, teen_web=None):
    env = {k: os.environ[k] for k in ("PATH", "HOME", "PYTHONPATH", "LANG", "TMPDIR")
           if k in os.environ}
    env.update(PGHOST=str(folder), PGPORT="55439", PYTHON_DOTENV_DISABLED="1",
               PYTHONDONTWRITEBYTECODE="1", NO_PROXY="*", PGUSER="qa_owner")
    cluster = str(folder / "data")
    run("initdb", "-D", cluster, "-U", "qa_owner", "-A", "trust", "--locale=C", "-E", "UTF8", env=env)
    run("pg_ctl", "-D", cluster, "-o", f"-k {folder} -p 55439 -c listen_addresses='' -c unix_socket_permissions=0700",
        "-l", str(folder / "pg.log"), "-w", "start", env=env)
    failed = []
    try:
        def create(name):
            run("createdb", name, env=env)
            return isolated_target(f"postgresql:///{name}?host={folder}&port=55439")
        for name in names:
            script = name if name.startswith("e2e_") else "e2e_smoke"
            extra = {"E2E_FEATURES": ""} if name == "empty" else (
                {"E2E_SEED_LEGACY": "1"} if name == "legacy" else {})
            if name == "qa_teen_web":
                script = name
                extra = {"QA_WEB_BUILD": str(teen_web), "QA_WEBKIT": os.getenv("QA_WEBKIT", "")}
            url = create("qa_" + name)
            try:
                output = run(sys.executable, f"scripts/{script}.py", url, env={**env, **extra}, timeout=240)
            except subprocess.CalledProcessError as exc:
                failed.append(name)
                # Omit response bodies, headers and database addresses.
                print(name, "FAILED", [s.split(":", 1)[0][:70] for s in exc.stdout.splitlines()
                      if s.startswith(("BAD ", "AssertionError", "TypeError", "ValueError", "RuntimeError"))][:8])
                print("locations", re.findall(r'File "[^"]*/([a-zA-Z_0-9]+.py)", line ([0-9]+)', exc.stdout)[-4:])
                continue
            print(name, "PASS", output.count("\nok ") + int(output.startswith("ok ")),
                  next((l for l in output.splitlines() if l.startswith(("updates sent:", "ledger load:"))), ""), flush=True)
        source = "qa_" + ("e2e_profiles" if "e2e_profiles" in names else names[0])
        dump = str(folder / "sample.dump")
        run("pg_dump", "-Fc", "-f", dump, source, env=env)
        create("qa_restored")
        run("pg_restore", "--exit-on-error", "-d", "qa_restored", dump, env=env)
        def snapshot(db):
            sql = ("select format('select %L, count(*), coalesce(sum(hashtextextended(row_to_json(t)::text,0)),0) "
                   "from %I as t;', tablename, tablename) "
                   "from pg_tables where schemaname = 'public' order by tablename")
            statements = run("psql", "-XAt", "-v", "ON_ERROR_STOP=1", db, "-c", sql, env=env)
            return run("psql", "-XAt", "-v", "ON_ERROR_STOP=1", db, "-c", statements, env=env)
        tables = snapshot(source)
        if not tables or tables != snapshot("qa_restored"):
            raise RuntimeError("Restore mismatch")
        print("restored counts and row checksums match", len(tables.splitlines()))
    finally:
        run("pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop", env=env)
    if failed:
        sys.exit("Failed suites: " + ", ".join(failed))


def main():
    available = [p.stem for p in sorted((ROOT / "scripts").glob("e2e_*.py"))] + ["empty", "legacy"]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="*", help=", ".join(available))
    parser.add_argument("--teen-web", type=Path, help="Also run offline WebKit against an exported app directory")
    args = parser.parse_args()
    names = list(dict.fromkeys(args.cases or available))
    if any(name not in available for name in names):
        parser.error("Unknown suite")
    if args.teen_web:
        args.teen_web = args.teen_web.resolve()
        if not (args.teen_web / "index.html").is_file():
            parser.error("Missing web export")
        names.append("qa_teen_web")
    with tempfile.TemporaryDirectory(prefix="kwqa_", dir="/tmp") as folder:
        exercise(Path(folder).resolve(), names, teen_web=args.teen_web)


if __name__ == "__main__":
    main()
