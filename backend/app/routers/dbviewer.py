"""Read-only database viewer for administrators.

Lets the admin (for example during a project demonstration) see the tables of
the connected PostgreSQL database, their columns, row counts and a sample of
rows, without needing a separate database client.

Safety:
  * administrator only,
  * read-only - it only runs SELECTs built from names that exist in the schema,
  * password / token columns are never returned.
"""
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from .. import models
from ..database import engine, get_db
from ..security import require_admin

router = APIRouter(prefix="/api/admin/database", tags=["database"])

HIDDEN_WORDS = ("password", "secret", "token")


def _hidden(col: str) -> bool:
    c = col.lower()
    return any(w in c for w in HIDDEN_WORDS)


def _plain(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat(sep=" ") if isinstance(v, datetime) else v.isoformat()
    return str(v)


def _tables() -> list[str]:
    return sorted(inspect(engine).get_table_names())


@router.get("")
def overview(db: Session = Depends(get_db), _admin: models.User = Depends(require_admin)):
    insp = inspect(engine)
    out = []
    for name in _tables():
        cols = [
            {"name": c["name"], "type": str(c["type"]), "hidden": _hidden(c["name"])}
            for c in insp.get_columns(name)
        ]
        pk = insp.get_pk_constraint(name).get("constrained_columns") or []
        fks = [
            f"{','.join(f['constrained_columns'])} -> {f['referred_table']}"
            for f in insp.get_foreign_keys(name)
        ]
        count = db.execute(text(f'SELECT count(*) FROM "{name}"')).scalar()
        out.append({"table": name, "rows": count, "columns": cols, "primary_key": pk, "foreign_keys": fks})
    return {
        "database": engine.url.database,
        "engine": f"PostgreSQL ({engine.dialect.name})",
        "host": engine.url.host or "local",
        "tables": out,
    }


@router.get("/{table}")
def rows(
    table: str,
    limit: int = Query(25, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    _admin: models.User = Depends(require_admin),
):
    if table not in _tables():          # only real table names are ever put in SQL
        raise HTTPException(status_code=404, detail="Unknown table")
    cols = [c["name"] for c in inspect(engine).get_columns(table) if not _hidden(c["name"])]
    if not cols:
        raise HTTPException(status_code=400, detail="Nothing to show for this table")
    col_sql = ", ".join(f'"{c}"' for c in cols)
    res = db.execute(text(f'SELECT {col_sql} FROM "{table}" ORDER BY 1 LIMIT :l OFFSET :o'), {"l": limit, "o": offset})
    total = db.execute(text(f'SELECT count(*) FROM "{table}"')).scalar()
    return {
        "table": table,
        "columns": cols,
        "rows": [[_plain(v) for v in r] for r in res.fetchall()],
        "total": total,
        "limit": limit,
        "offset": offset,
    }
