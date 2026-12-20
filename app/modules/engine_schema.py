"""§17.1759 — SQL written for the engine names tables and columns that exist.

Live (job 2772acae "Paper-trading research lab", 2026-10-23): T2 wrote the Alembic revision for the lab's tables and
T16, the audit writer that stands on it, inserted

    INSERT INTO risk_checks (…, risk_results, blocking_reasons)        # T2's risk_checks has max_position_pct, …, reason
    INSERT INTO broker_orders (…, status, broker_response)             # no column broker_response
    INSERT INTO audit_events (model_name, data_timestamp, event_type, payload)   # no migration creates audit_events

and passed: §17.1749's gate checks names in Python, not names in SQL strings, and the verifier never read the two
steps side by side. Every one of these fails on the first write. The lab's own README (T28) found the drift after
the fact.

What a table has is known before the code runs: the engine's tables are in the live database (information_schema),
and a table this job adds is in a sibling step's migration (`op.create_table`, `op.add_column`, or SQL in
`op.execute`). `unknown_schema_refs` reads the SQL in the output's Python string literals and refuses an
INSERT/UPDATE/DELETE/SELECT on a table neither has, and an INSERT or UPDATE of a column the table does not have. A
table whose columns cannot all be read (a migration built them in a way this cannot follow) is checked by name only.
"""
from __future__ import annotations

import ast
import re

from app.modules.execution_codegen_gate import PYTHON_LANGS, extract_code_blocks

#: table name -> its columns, or None when the name is known but its columns are not all readable
Tables = dict[str, "set[str] | None"]

_IDENT = r'"?([A-Za-z_][A-Za-z0-9_]*)"?'
_QUAL = r'(?:"?[A-Za-z_][A-Za-z0-9_]*"?\.)?'          # an optional schema (public.x)
#: SQL as code writes it -- the verb in capitals (a docstring "Update the row …" is prose, not a statement)
_SQL_START = re.compile(r"^\s*(?:--[^\n]*\n\s*)*(SELECT|WITH|INSERT|UPDATE|DELETE)\b")
_INSERT = re.compile(r"\bINSERT\s+INTO\s+" + _QUAL + _IDENT + r"\s*\(([^()]*)\)", re.I)
_INSERT_TABLE = re.compile(r"\bINSERT\s+INTO\s+" + _QUAL + _IDENT, re.I)
_UPDATE = re.compile(r"\bUPDATE\s+" + _QUAL + _IDENT + r"\s+(?:AS\s+\w+\s+|\w+\s+)?SET\s+(.*?)(?=\bWHERE\b|\bRETURNING\b|\bFROM\b|$)",
                     re.I | re.S)
_DELETE = re.compile(r"\bDELETE\s+FROM\s+" + _QUAL + _IDENT, re.I)
_FROM = re.compile(r"(?<![A-Za-z_])(?<!DISTINCT )(FROM|JOIN)\s+(?:(?:LATERAL|ONLY)\s+)?(" + _QUAL
                   + r')"?([A-Za-z_][A-Za-z0-9_]*)(?![A-Za-z0-9_])"?(?!\s*[(.])', re.I)
_CTE = re.compile(r"(?:\bWITH\s+(?:RECURSIVE\s+)?|,\s*)" + _IDENT + r"\s+AS\s+(?:NOT\s+)?(?:MATERIALIZED\s+)?\(", re.I)
_SET_COL = re.compile(r'(?:^|,)\s*"?([A-Za-z_][A-Za-z0-9_]*)"?\s*=(?!=)')
_CREATE = re.compile(r"\bCREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?" + _QUAL + _IDENT + r"\s*\((.*)\)", re.I | re.S)
_ALTER_ADD = re.compile(r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?" + _QUAL + _IDENT
                        + r"\s+ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?" + _IDENT, re.I)
#: `EXTRACT(EPOCH FROM ts)`, `SUBSTRING(x FROM 2)`, `TRIM(BOTH ' ' FROM s)`: FROM inside a function, not a table
_FN_FROM = re.compile(r"\b(?:EPOCH|YEAR|MONTH|DAY|HOUR|MINUTE|SECOND|DOW|DOY|WEEK|QUARTER|BOTH|LEADING|TRAILING)\s*$", re.I)
_NOT_COLUMNS = {"PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "CONSTRAINT", "EXCLUDE", "LIKE"}


def _strings(tree: ast.AST) -> list[str]:
    """Every string literal in the code; an f-string's holes become `{}` (a dynamic name is never checked)."""
    out: list[str] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            out.append(n.value)
        elif isinstance(n, ast.JoinedStr):
            out.append("".join(v.value if isinstance(v, ast.Constant) else "{}" for v in n.values))
    return out


def _columns_of_create(body: str) -> set[str]:
    cols: set[str] = set()
    depth, cur, parts = 0, "", []
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    for p in parts:
        m = re.match(r'\s*"?([A-Za-z_][A-Za-z0-9_]*)"?', p)
        if m and m.group(1).upper() not in _NOT_COLUMNS:
            cols.add(m.group(1).lower())
    return cols


_ALTER_RENAME_COL = re.compile(r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?" + _QUAL + _IDENT
                               + r"\s+RENAME\s+(?:COLUMN\s+)?" + _IDENT + r"\s+TO\s+" + _IDENT, re.I)
_ALTER_DROP_COL = re.compile(r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?" + _QUAL + _IDENT
                             + r"\s+DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?" + _IDENT, re.I)
_ALTER_RENAME_TABLE = re.compile(r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?" + _QUAL + _IDENT
                                 + r"\s+RENAME\s+TO\s+" + _QUAL + _IDENT, re.I)
_NOT_A_COLUMN_AFTER_DROP = {"CONSTRAINT", "DEFAULT", "NOT", "IDENTITY", "EXPRESSION"}


def _add_column(into: dict, table: str, col: str | None) -> None:
    if into.get(table) is not None and col:
        into[table].add(col.lower())
    elif table not in into:
        into[table] = None


def _rename_column(into: dict, table: str, old: str, new: str) -> None:
    """§17.2447 — a column renamed in a later revision is known by its NEW name."""
    cols = into.get(table)
    if cols is None:
        into.setdefault(table, None)
        return
    if old.lower() in cols:
        cols.discard(old.lower())
        cols.add(new.lower())
    else:
        into[table] = None                                 # renaming what the reader never saw: names only


def _drop_column(into: dict, table: str, col: str) -> None:
    if into.get(table) is not None:
        into[table].discard(col.lower())


def _rename_table(into: dict, old: str, new: str) -> None:
    into[new.lower()] = into.pop(old.lower(), None)


def _sql_tables(sql: str, into: dict) -> None:
    """The tables a migration's SQL creates and changes, one statement at a time IN ORDER (§17.2447: a rename or drop
    applies to what the statements before it built)."""
    for stmt in sql.split(";"):                            # one statement at a time: the column list ends at its `)`
        m = _CREATE.search(stmt)
        if m:
            into[m.group(1).lower()] = _columns_of_create(m.group(2))
            continue
        m = _ALTER_RENAME_TABLE.search(stmt)
        if m:
            _rename_table(into, m.group(1), m.group(2))
            continue
        m = _ALTER_RENAME_COL.search(stmt)
        if m:
            _rename_column(into, m.group(1).lower(), m.group(2), m.group(3))
            continue
        for m in _ALTER_DROP_COL.finditer(stmt):
            if m.group(2).upper() not in _NOT_A_COLUMN_AFTER_DROP:
                _drop_column(into, m.group(1).lower(), m.group(2))
        for m in _ALTER_ADD.finditer(stmt):
            _add_column(into, m.group(1).lower(), m.group(2))


def _column_name(call: ast.AST, local_fns: dict) -> str | None | bool:
    """The name an `sa.Column(...)` (or a local helper returning one) declares; False when it is not a column."""
    if not isinstance(call, ast.Call):
        return False
    fn = call.func
    fname = fn.attr if isinstance(fn, ast.Attribute) else fn.id if isinstance(fn, ast.Name) else ""
    if fname == "Column":
        a = call.args[0] if call.args else None
        return a.value if isinstance(a, ast.Constant) and isinstance(a.value, str) else None
    if fname in local_fns:                                  # `_uuid_pk()` → the column its body returns
        fdef = local_fns[fname]
        ret = next((r.value for r in ast.walk(fdef) if isinstance(r, ast.Return)), None)
        if isinstance(ret, ast.Call) and (getattr(ret.func, "attr", None) or getattr(ret.func, "id", None)) == "Column":
            a = ret.args[0] if ret.args else None
            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                return a.value
            if isinstance(a, ast.Name):                     # the helper's parameter: the call's argument or default
                params = [p.arg for p in fdef.args.args]
                if a.id in params:
                    i = params.index(a.id)
                    kw = next((k.value for k in call.keywords if k.arg == a.id), None)
                    defaults = fdef.args.defaults
                    j = i - (len(params) - len(defaults))
                    for cand in ((call.args[i] if i < len(call.args) else None), kw,
                                 (defaults[j] if 0 <= j < len(defaults) else None)):
                        if cand is not None:
                            v = cand.value if isinstance(cand, ast.Constant) else None
                            return v if isinstance(v, str) else None
        return None
    return False                                            # sa.Index, sa.UniqueConstraint, … — not a column


def tables_in_code(texts: list[str]) -> Tables:
    """The tables a set of step outputs create or extend, read from their migrations' Python and SQL."""
    found: dict = {}
    for t in texts:
        for lang, code in extract_code_blocks(t or ""):
            if lang in PYTHON_LANGS:
                try:
                    tree = ast.parse(code)
                except SyntaxError:
                    continue
                consts = {n.targets[0].id: n.value for n in tree.body
                          if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)}
                local_fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
                # §17.2447 — in SOURCE order: `ast.walk` is breadth-first, and a rename must apply after its create
                calls = sorted((n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)),
                               key=lambda n: (n.lineno, n.col_offset))
                for n in calls:
                    args = [a.value if isinstance(a, ast.Constant) and isinstance(a.value, str) else None for a in n.args]
                    kw = {k.arg: (k.value.value if isinstance(k.value, ast.Constant) else None) for k in n.keywords if k.arg}
                    if n.func.attr == "alter_column" and len(args) >= 2 and args[0] and args[1]:
                        if isinstance(kw.get("new_column_name"), str):
                            _rename_column(found, args[0].lower(), args[1], kw["new_column_name"])
                        continue
                    if n.func.attr == "drop_column" and len(args) >= 2 and args[0] and args[1]:
                        _drop_column(found, args[0].lower(), args[1])
                        continue
                    if n.func.attr == "rename_table" and len(args) >= 2 and args[0] and args[1]:
                        _rename_table(found, args[0], args[1])
                        continue
                    if n.func.attr == "batch_alter_table" and args and args[0]:
                        found[args[0].lower()] = None      # ops the reader cannot interpret: names only, never refuse
                        continue
                    if n.func.attr == "create_table" and n.args and isinstance(n.args[0], ast.Constant):
                        name = str(n.args[0].value).lower()
                        cols: set[str] | None = set()
                        for a in n.args[1:]:
                            items = [a]
                            if isinstance(a, ast.Starred):
                                src = consts.get(a.value.id) if isinstance(a.value, ast.Name) else None
                                # §17.1782 — or `*_audit_columns()`: a local function returning a list of columns
                                # (live f00ea97f T3 -- unread, every table of the job was names-only, so no column
                                # check ran on any step that wrote or read them)
                                if (src is None and isinstance(a.value, ast.Call) and isinstance(a.value.func, ast.Name)
                                        and a.value.func.id in local_fns):
                                    src = next((r.value for r in ast.walk(local_fns[a.value.func.id])
                                                if isinstance(r, ast.Return)), None)
                                items = list(src.elts) if isinstance(src, (ast.List, ast.Tuple)) else [None]
                            for it in items:
                                c = _column_name(it, local_fns) if it is not None else None
                                if c is None:
                                    cols = None
                                elif c is not False and cols is not None:
                                    cols.add(str(c).lower())
                            if cols is None:
                                break
                        found[name] = cols
                    elif n.func.attr == "add_column" and len(n.args) >= 2 and isinstance(n.args[0], ast.Constant):
                        name = str(n.args[0].value).lower()
                        c = _column_name(n.args[1], local_fns)
                        if found.get(name) is not None and isinstance(c, str):
                            found[name].add(c.lower())
                        elif name not in found:
                            found[name] = None
                for s in _strings(tree):
                    _sql_tables(s, found)
            elif lang.lower() in ("sql", "postgres", "postgresql", "psql"):
                _sql_tables(code, found)
    return found


def foreign_keys_in_code(texts: list[str]) -> dict[str, dict[str, str]]:
    """§17.1789 — `{table: {column: "parent.column"}}` from a job's migrations (`sa.Column(..., sa.ForeignKey("p.id"))`).
    Live (job f00ea97f T18): a test inserted into `broker_order_id` without the `approval` row its `approval_id`
    references, and the scratch database refused it -- the step was shown the columns, never what they reference."""
    out: dict[str, dict[str, str]] = {}
    for t in texts:
        for lang, code in extract_code_blocks(t or ""):
            if lang not in PYTHON_LANGS:
                continue
            try:
                tree = ast.parse(code)
            except SyntaxError:
                continue
            for n in ast.walk(tree):
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "create_table"
                        and n.args and isinstance(n.args[0], ast.Constant)):
                    continue
                table = str(n.args[0].value).lower()
                for col in n.args[1:]:
                    if not (isinstance(col, ast.Call) and (getattr(col.func, "attr", None) or getattr(col.func, "id", None)) == "Column"
                            and col.args and isinstance(col.args[0], ast.Constant)):
                        continue
                    for a in col.args[1:]:
                        if (isinstance(a, ast.Call) and (getattr(a.func, "attr", None) or getattr(a.func, "id", None)) == "ForeignKey"
                                and a.args and isinstance(a.args[0], ast.Constant)):
                            out.setdefault(table, {})[str(col.args[0].value).lower()] = str(a.args[0].value).lower()
            for s in _strings(tree):                 # REFERENCES in SQL DDL
                for stmt in s.split(";"):
                    m = _CREATE.search(stmt)
                    if not m:
                        continue
                    for c, ref_t, ref_c in re.findall(r'"?(\w+)"?\s+[^,]*?\bREFERENCES\s+"?(\w+)"?\s*\(\s*"?(\w+)"?\s*\)',
                                                      m.group(2), re.I):
                        out.setdefault(m.group(1).lower(), {})[c.lower()] = f"{ref_t.lower()}.{ref_c.lower()}"
    return out


def column_rules_in_code(texts: list[str]) -> dict[str, dict]:
    """§17.1794 — `{table: {"json": [cols], "checks": [sql]}}` from a job's migrations. Live (job f00ea97f T24D): its
    tests passed a dict into the JSON column `payload` through `text()` (asyncpg: "descriptor 'encode' for 'str'
    objects doesn't apply to a 'dict' object") and a `source` the CHECK constraint refuses -- the step was shown
    the column names, never their type or their allowed values."""
    out: dict[str, dict] = {}
    for t in texts:
        for lang, code in extract_code_blocks(t or ""):
            if lang not in PYTHON_LANGS:
                continue
            try:
                tree = ast.parse(code)
            except SyntaxError:
                continue
            for n in ast.walk(tree):
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "create_table"
                        and n.args and isinstance(n.args[0], ast.Constant)):
                    continue
                rules = out.setdefault(str(n.args[0].value).lower(),
                                       {"json": [], "checks": [], "required": [], "unique": [], "not_null": []})
                for a in n.args[1:]:
                    if not isinstance(a, ast.Call):
                        continue
                    fname = getattr(a.func, "attr", None) or getattr(a.func, "id", None)
                    if fname == "Column" and a.args and isinstance(a.args[0], ast.Constant) and len(a.args) > 1:
                        typ = a.args[1]
                        tname = (getattr(typ, "attr", None) or getattr(typ, "id", None)
                                 or getattr(getattr(typ, "func", None), "attr", None) or "")
                        col = str(a.args[0].value).lower()
                        if str(tname).upper() in ("JSON", "JSONB"):
                            # §17.1798 — the type is shown: a `json` column told `CAST(... AS jsonb)` drew a refusal
                            rules["json"].append(f"{col} ({str(tname).lower()})")
                        # §17.1800 — a column a row must carry (NOT NULL, no default) and a UNIQUE column; live
                        # (f00ea97f T25E2) tests omitted `signal.ingested_item_id` and reused one external_id
                        kw = {k.arg: k.value for k in a.keywords if k.arg}
                        if _is_false(kw.get("nullable")):                # §17.1895 NOT NULL, default or not
                            rules["not_null"].append(col)
                        if (_is_false(kw.get("nullable")) and "default" not in kw and "server_default" not in kw
                                and not _is_true(kw.get("primary_key"))):
                            rules["required"].append(col)
                        if _is_true(kw.get("unique")):
                            rules["unique"].append(f"({col})")
                    elif fname == "CheckConstraint" and a.args and isinstance(a.args[0], ast.Constant):
                        rules["checks"].append(str(a.args[0].value))
                    elif fname == "UniqueConstraint":
                        cols = [str(x.value).lower() for x in a.args if isinstance(x, ast.Constant)]
                        if cols:
                            rules["unique"].append(f"({', '.join(cols)})")
    return {k: v for k, v in out.items() if any(v.values())}


def _is_false(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _is_true(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


async def live_tables(db) -> Tables:
    """The engine's own tables and their columns, from the database it is running on."""
    from sqlalchemy import text
    rows = (await db.execute(text(
        "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public'"))).all()
    out: dict = {}
    for t, c in rows:
        out.setdefault(str(t).lower(), set()).add(str(c).lower())
    return out


def _known(table: str, tables: Tables) -> bool:
    return table.lower() in tables


def where_a_column_is(col: str, table: str, tables: Tables, fks: dict | None) -> str:
    """§17.1791 — "`ticker` is on `proposal` -- reach it from `fill` via fill.broker_order_id → broker_order_id.proposal_id
    → proposal". Live (job f00ea97f T24, the dashboard): `SELECT … ticker … FROM fill` refused round after round;
    the refusal never said where `ticker` lives."""
    owners = sorted(t for t, cols in tables.items() if cols and col in cols and t != table)
    if not owners:
        # §17.1793 — or its singular / plural (live f00ea97f T24: `proposal.sources`; the job has `ingested_item.source`)
        alt = col[:-1] if col.endswith("s") else col + "s"
        found = [t for t, cols in tables.items() if cols and alt in cols and t != table]
        if found:
            return where_a_column_is(alt, table, tables, fks).replace(f"`{alt}` is on", f"`{alt}` (not `{col}`) is on")
        return ""
    fks = fks or {}
    # breadth-first over the foreign keys, from `table` outward (child → parent), at most 3 hops
    paths: dict[str, list[str]] = {table: []}
    frontier = [table]
    for _ in range(3):
        nxt = []
        for t in frontier:
            for c, ref in (fks.get(t) or {}).items():
                parent = ref.split(".")[0]
                if parent not in paths:
                    paths[parent] = paths[t] + [f"{t}.{c} → {ref}"]
                    nxt.append(parent)
        frontier = nxt
    reach = [o for o in owners if o in paths]
    if reach:
        o = reach[0]
        return f"; `{col}` is on `{o}` -- reach it from `{table}` with a JOIN along {' , '.join(paths[o])}"
    return f"; `{col}` is on {', '.join('`' + o + '`' for o in owners[:4])}"


#: §17.1990 — module users: leaf -> {"writes": tables, "reads": tables, "funcs": public function names}
Users = dict[str, dict]


def tables_used(code: str) -> tuple[set[str], set[str]]:
    """§17.1990 — the tables a module's SQL writes (INSERT/UPDATE/DELETE) and reads (FROM/JOIN), by name."""
    try:
        tree = ast.parse(code or "")
    except SyntaxError:
        return set(), set()
    writes: set[str] = set()
    reads: set[str] = set()
    for sql in _strings(tree):
        if not _SQL_START.match(sql) or _CREATE.search(sql):
            continue
        ctes = {m.group(1).lower() for m in _CTE.finditer(sql)}
        for rx in (_INSERT_TABLE, _DELETE):
            writes |= {m.group(1).lower() for m in rx.finditer(sql)}
        writes |= {m.group(1).lower() for m in re.finditer(r"\bUPDATE\s+" + _QUAL + _IDENT + r"\s", sql, re.I)}
        for m in _FROM.finditer(sql):
            if (m.group(2) and m.group(2).strip('".').lower() != "public") or _FN_FROM.search(sql[:m.start()]):
                continue
            reads.add(m.group(3).lower())
        writes -= ctes
        reads -= ctes | writes
    return {t for t in writes if "{" not in t}, {t for t in reads if "{" not in t}


def _norm_words(name: str) -> set[str]:
    """`paper_spy_bars` -> {paper, spy, bar}: lower-case, singular, no digits."""
    return {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
            for w in re.split(r"[^a-z0-9]+", name.lower()) if len(w) >= 3 and not w.isdigit()}


def modules_named_like(guess: str, users: Users) -> list[str]:
    """§17.1990 — the modules whose name shares the guess's rarest words (a word in many module names -- `paper` --
    names nothing): `paper_audit_trail` -> `paper_audit_trail_writer`; the best-scoring ones only."""
    words = {m: _norm_words(m) for m in users}
    df: dict[str, int] = {}
    for ws in words.values():
        for w in ws:
            df[w] = df.get(w, 0) + 1
    want = {w for w in _norm_words(guess) if 0 < df.get(w, 0) <= 3}
    # a tie goes to the module whose name starts like the guess (`paper_spy_daily`: the `paper_` module over another)
    lead = guess.lower().split("_")[0]
    scored = {m: sum(1 / df[w] for w in want & ws) + 0.01 * (m.split("_")[0] == lead)
              for m, ws in words.items() if want & ws}
    if not scored:
        return []
    top = max(scored.values())
    return sorted(m for m, s in scored.items() if s >= top - 1e-9)[:3]


def _uses(mod: str, u: dict, tables: Tables) -> str:
    w = sorted(t for t in u.get("writes") or () if t in tables)
    r = sorted(t for t in u.get("reads") or () if t in tables and t not in w)
    bits = ([f"writes {', '.join('`' + t + '`' for t in w)}"] if w else []) + \
           ([f"reads {', '.join('`' + t + '`' for t in r)}"] if r else [])
    return f"`{mod}` " + " and ".join(bits) if bits else ""


def where_a_table_is(guess: str, tables: Tables, users: Users | None = None,
                     using: set[str] | frozenset[str] = frozenset()) -> str:
    """§17.1990 — the real tables a guessed one was reaching for. Live (job 69fe61c4 T8, the lab dashboard, six
    attempts): `paper_audit_trail`, `paper_spy_bars`, `paper_spy_daily` were each refused "there is no table" and
    each redraft guessed again -- the lab's audit trail is the seven tables `paper_audit_trail_writer` writes, and
    SPY bars are stored nowhere (`paper_spy_benchmark_tracker` fetches them; `pnl.spy_benchmark_return` keeps the
    return). Named: tables sharing a word with the guess, columns sharing a rare word, the module named like the
    guess and what it writes (or that it keeps no table), and the tables the modules this code uses read and write."""
    users = users or {}
    g = _norm_words(guess)
    out: list[str] = []
    tdf: dict[str, int] = {}
    for t in tables:
        for w in _norm_words(t):
            tdf[w] = tdf.get(w, 0) + 1
    # a word in at most 3 table names (`log` is in four -- `paper_audit_log` is not `error_logs`)
    named = sorted(t for t in tables if any(tdf[w] <= 3 for w in (_norm_words(t) & g) - {"paper"}))
    if named:
        out.append(f"tables named like it: {', '.join('`' + t + '`' for t in named[:6])}")
    # a column word in at most 3 tables (`spy` in `pnl.spy_benchmark_return`; never `id`, `ts`, `status`)
    cdf: dict[str, int] = {}
    for cols in tables.values():
        for w in {w for c in cols or () for w in _norm_words(c)}:
            cdf[w] = cdf.get(w, 0) + 1
    # ... and not a word several tables are named with (`log`: a kind of table, never a column's subject)
    rare = {w for w in g if 0 < cdf.get(w, 0) <= 3 and tdf.get(w, 0) < 2} - {"paper"}
    cols = sorted(f"`{t}.{c}`" for t, cs in tables.items() if t not in named for c in cs or () if _norm_words(c) & rare)
    if cols:
        out.append(f"columns named like it: {', '.join(cols[:4])}")
    like = modules_named_like(guess, users)
    stored = bool(named) or any(_uses(m, users[m], tables) for m in like)
    for m in like:
        u = users[m]
        line = _uses(m, u, tables)
        if line:
            out.append(line)
            continue
        fns = ", ".join([f for f in u.get("funcs") or () if not f.startswith("_")][:4])
        # nothing like it is stored anywhere: say so, and what computes it (SPY bars: fetched, never kept)
        out.append((f"the engine stores no such data -- `{m}` computes it when called" if not stored
                    else f"`{m}` keeps no table -- it computes when called") + (f" ({fns})" if fns else ""))
    seen = set(like)
    use = [ln for m in sorted(using) if m in users and m not in seen and (ln := _uses(m, users[m], tables))]
    if use:
        out.append("the modules this code uses: " + "; ".join(use[:4]))
    return ("; " + "; ".join(out)) if out else ""


def unknown_schema_refs(output: str, tables: Tables, job_tables: set[str] | frozenset[str] = frozenset(),
                        fks: dict | None = None, users: Users | None = None,
                        using: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Every table or column the output's SQL names that neither the engine's database nor this job's migrations
    have. ``tables`` is the union of both; the output's own migrations are added here."""
    known: dict = dict(tables)
    for k, v in tables_in_code([output]).items():
        known[k] = v if k not in known or known[k] is None else (known[k] | v if v is not None else known[k])
    found: list[str] = []

    def note(msg: str) -> None:
        if msg not in found:
            found.append(msg)

    for lang, code in extract_code_blocks(output or ""):
        if lang not in PYTHON_LANGS:
            continue
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        for sql in _strings(tree):
            if not _SQL_START.match(sql) or _CREATE.search(sql):
                continue
            ctes = {m.group(1).lower() for m in _CTE.finditer(sql)}

            def table_ok(t: str, where: str, *, ctes: set[str] = ctes) -> bool:
                if "{" in t or t.lower() in ctes:
                    return False
                if not _known(t, known):
                    # §17.1784 — and which ones there ARE: live (f00ea97f T24, four attempts) the dashboard was told
                    # `positions`, `broker_orders`, `paper_positions` did not exist and guessed a new name each time
                    have = sorted(job_tables) if job_tables else []
                    note(f"`{where}`: there is no table `{t}` -- not in the engine's database, and no step of this "
                         "job creates it (a new table is an Alembic revision a step of this job writes)"
                         + (f"; this job's tables are {', '.join('`' + h + '`' for h in have)}" if have else "")
                         + where_a_table_is(t, known, users, using))                          # §17.1990
                    return False
                return known[t.lower()] is not None

            for m in _INSERT_TABLE.finditer(sql):
                table_ok(m.group(1), f"INSERT INTO {m.group(1)}")
            for m in _INSERT.finditer(sql):
                t = m.group(1)
                if "{" in m.group(2) or not (_known(t, known) and known[t.lower()] is not None):
                    continue
                cols = [c.strip().strip('"').lower() for c in m.group(2).split(",") if c.strip()]
                missing = [c for c in cols if c not in known[t.lower()]]
                if missing:
                    have = ", ".join(sorted(known[t.lower()]))
                    note(f"`INSERT INTO {t} (…)`: `{t}` has no column {', '.join('`' + c + '`' for c in missing)} "
                         f"(it has {have})" + where_a_column_is(missing[0], t.lower(), known, fks))
            for m in _UPDATE.finditer(sql):
                t = m.group(1)
                if not table_ok(t, f"UPDATE {t}") or "{" in m.group(2):
                    continue
                missing = [c.lower() for c in _SET_COL.findall(m.group(2)) if c.lower() not in known[t.lower()]]
                if missing:
                    note(f"`UPDATE {t} SET …`: `{t}` has no column {', '.join('`' + c + '`' for c in missing)} "  # noqa: S608 — finding message, not SQL
                         f"(it has {', '.join(sorted(known[t.lower()]))})")
            for m in _DELETE.finditer(sql):
                table_ok(m.group(1), f"DELETE FROM {m.group(1)}")  # noqa: S608 — finding message, not SQL
            for m in _FROM.finditer(sql):
                if m.group(2) and m.group(2).strip('".').lower() != "public":
                    continue                                 # information_schema.x, pg_catalog.y
                if _FN_FROM.search(sql[:m.start()]):
                    continue
                if m.group(1).upper() == "FROM" and re.search(r"\bDELETE\s*$", sql[:m.start()], re.I):
                    continue                                 # DELETE FROM is checked above
                table_ok(m.group(3), f"{m.group(1).upper()} {m.group(3)}")
            # §17.1782 — and the columns a plain one-table SELECT reads. Live (job f00ea97f T13): `SELECT …
            # publication_time, fetched_time FROM ingested_item` against a migration that made `published_ts` /
            # `fetched_ts`; the verifier caught it, the mocked tests could not. Only the unambiguous shape is read: one
            # table, no JOIN / subquery / CTE / UNION; bare names in the select list, and `col <op>` in WHERE / ORDER BY.
            for col, t in _plain_select_columns(sql, ctes):
                if _known(t, known) and known[t.lower()] is not None and col not in known[t.lower()]:
                    note(f"`SELECT … {col} … FROM {t}`: `{t}` has no column `{col}` "  # noqa: S608 — finding message, not SQL
                         f"(it has {', '.join(sorted(known[t.lower()]))})" + where_a_column_is(col, t.lower(), known, fks))
    return found


_PLAIN_SELECT = re.compile(r"^\s*SELECT\s+(?:DISTINCT\s+)?(?P<cols>.+?)\s+FROM\s+" + _QUAL + r'"?(?P<t>[A-Za-z_][A-Za-z0-9_]*)"?'
                           r"(?:\s+(?:AS\s+)?(?P<alias>[A-Za-z_][A-Za-z0-9_]*))?(?P<rest>(?:\s+(?:WHERE|ORDER|GROUP|LIMIT|OFFSET|FOR|HAVING)\b.*)?)\s*;?\s*$",
                           re.I | re.S)
_SQL_WORDS = {"and", "or", "not", "null", "is", "in", "like", "ilike", "between", "true", "false", "asc", "desc",
              "limit", "offset", "by", "order", "group", "having", "as", "on", "now", "interval", "current_date",
              "current_timestamp", "case", "when", "then", "else", "end", "distinct", "any", "all", "exists",
              "nulls", "first", "last", "for", "update", "share", "skip", "locked", "nowait", "of", "at", "time",
              "zone", "date", "timestamp", "timestamptz", "text", "int", "integer", "bigint", "numeric", "jsonb",
              "json", "uuid", "boolean", "where"}


def _plain_select_columns(sql: str, ctes: set[str]) -> list[tuple[str, str]]:
    """(column, table) pairs a one-table SELECT names unambiguously; [] for any other shape."""
    if re.search(r"\b(?:JOIN|UNION|INTERSECT|EXCEPT|LATERAL)\b|\(\s*SELECT\b", sql, re.I) or "{" in sql:
        return []
    m = _PLAIN_SELECT.match(sql)
    if not m or m.group("t").lower() in ctes:
        return []
    t, alias = m.group("t"), (m.group("alias") or "")
    if alias.upper() in {"WHERE", "ORDER", "GROUP", "LIMIT", "OFFSET", "FOR", "HAVING"}:
        alias = ""
    out: list[tuple[str, str]] = []
    # a name the select list defines (`COUNT(*) AS calls`) is not a column (measured: `ORDER BY calls` twice)
    aliases = {a.lower() for a in re.findall(r"\bAS\s+\"?([A-Za-z_][A-Za-z0-9_]*)", m.group("cols"), re.I)}
    for item in _split_top(m.group("cols")):
        item = re.sub(r"\s+AS\s+\w+\s*$", "", item.strip(), flags=re.I)
        if alias:
            item = re.sub(rf"^{re.escape(alias)}\.", "", item)
        name = re.fullmatch(r'"?([A-Za-z_][A-Za-z0-9_]*)"?', item)
        if name and name.group(1).lower() not in _SQL_WORDS:
            out.append((name.group(1).lower(), t))
    rest = re.sub(r"'(?:[^']|'')*'", "''", m.group("rest") or "")
    rest = re.sub(r":[A-Za-z_]\w*|\$\d+", " ", rest)            # bound parameters are not columns
    for c in re.findall(r"(?:\bWHERE|\bAND|\bOR|\bBY|,)\s+(?:" + (re.escape(alias) + r"\." if alias else "") +
                        r')?"?([A-Za-z_][A-Za-z0-9_]*)"?\s*(?:=|<>|!=|<=|>=|<|>|\bIN\b|\bIS\b|\bLIKE\b|\bILIKE\b|'
                        r"\bBETWEEN\b|\bASC\b|\bDESC\b|,|$)", rest, re.I):
        if c.lower() not in _SQL_WORDS and c.lower() not in aliases:
            out.append((c.lower(), t))
    return out


def _split_top(text: str) -> list[str]:
    parts, depth, cur = [], 0, ""
    for ch in text:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    return parts + [cur]
