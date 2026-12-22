"""Read-only Turso query tool for the finance-analyst agent.

Usage:
  python turso_read.py "SELECT ..."          run one read-only query (markdown table)
  python turso_read.py --tables              list tables and views
  python turso_read.py --schema <table>      columns of one table or view
  python turso_read.py --limit 500 "SELECT ..."   raise the row cap (default 200, max 2000)
  python turso_read.py --csv "SELECT ..."    CSV output instead of markdown

Only one statement per call, and only SELECT / WITH ... SELECT. Anything that
could write (INSERT, UPDATE, DELETE, REPLACE, CREATE, DROP, ALTER, ATTACH,
PRAGMA writes, VACUUM ...) is refused before it reaches the database.
The pipeline writes through db.upsert and its own scripts; this tool never does.
"""
import csv
import io
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402

WRITE_WORDS = re.compile(
    r"\b(insert|update|delete|replace|upsert|create|drop|alter|attach|detach|"
    r"vacuum|reindex|analyze|pragma|begin|commit|rollback|savepoint|release|truncate)\b",
    re.I,
)


def strip_sql(sql: str) -> str:
    """Remove comments and string literals so keyword checks can't be fooled or misfire."""
    sql = re.sub(r"--[^\n]*", " ", sql)
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    sql = re.sub(r"'(?:[^']|'')*'", "''", sql)
    sql = re.sub(r'"(?:[^"]|"")*"', '""', sql)
    return sql


def check_read_only(sql: str) -> str | None:
    bare = strip_sql(sql).strip().rstrip(";").strip()
    if ";" in bare:
        return "only one statement per call"
    if not re.match(r"^(select|with)\b", bare, re.I):
        return "only SELECT or WITH ... SELECT queries are allowed"
    m = WRITE_WORDS.search(bare)
    if m:
        return f"'{m.group(0)}' is not allowed in a read-only query"
    return None


def fmt(v):
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.6g}"
    return str(v).replace("|", "\\|").replace("\n", " ")


def run(sql: str, limit: int, as_csv: bool, trusted: bool = False) -> int:
    err = None if trusted else check_read_only(sql)
    if err:
        print(f"REFUSED: {err}", file=sys.stderr)
        return 2
    wrapped = f"SELECT * FROM ({sql.strip().rstrip(';')}) LIMIT {limit + 1}"
    with db.get_client() as client:
        rs = client.execute(wrapped)
    cols, rows = list(rs.columns), [list(r) for r in rs.rows]
    more = len(rows) > limit
    rows = rows[:limit]
    out = sys.stdout
    if as_csv:
        w = csv.writer(out)
        w.writerow(cols)
        w.writerows(rows)
    else:
        out.write("| " + " | ".join(cols) + " |\n")
        out.write("|" + " --- |" * len(cols) + "\n")
        for r in rows:
            out.write("| " + " | ".join(fmt(v) for v in r) + " |\n")
    out.write(f"\n{len(rows)} row(s){' — truncated at limit, refine the query or raise --limit' if more else ''}\n")
    return 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    limit, as_csv = 200, False
    if "--csv" in args:
        args.remove("--csv")
        as_csv = True
    if "--limit" in args:
        i = args.index("--limit")
        limit = max(1, min(2000, int(args[i + 1])))
        del args[i:i + 2]
    if args[:1] == ["--tables"]:
        return run("SELECT type, name FROM sqlite_master WHERE type IN ('table','view') "
                   "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '_litestream%' ORDER BY type, name",
                   500, as_csv, trusted=True)
    if args[:1] == ["--schema"] and len(args) == 2:
        name = args[1]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            print("REFUSED: bad table name", file=sys.stderr)
            return 2
        return run(f"SELECT name, type, pk FROM pragma_table_info('{name}')", 500, as_csv, trusted=True)
    if len(args) != 1:
        print(__doc__)
        return 1
    return run(args[0], limit, as_csv)


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
    sys.stdout.flush()
    os._exit(code)  # libsql client threads hang on normal exit
