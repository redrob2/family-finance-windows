"""Keeps an existing database in step with the code after an update.

New tables are created by db.create_all(). New columns on existing tables
are added here: each table is compared with its model and any missing
column is added with ALTER TABLE. Before changing anything, the database
is copied to DATA_PATH/backups (the newest few copies are kept).

Changes that can't be expressed as "add a column" (renames, data fixes) go
in STEPS, each run once and recorded in the schema_version setting.
"""
import os
import sqlite3
from datetime import datetime

from flask import current_app
from sqlalchemy import Boolean, DateTime, Float, Integer, inspect, text

from .extensions import db

KEEP_BACKUPS = 5

# (version, description, function(connection)) - append only, never reorder
STEPS = []


def _db_file():
    uri = current_app.config['SQLALCHEMY_DATABASE_URI']
    if not uri.startswith('sqlite:///'):
        return None
    return uri[len('sqlite:///'):]


def backup(reason='upgrade'):
    """Consistent copy of the SQLite file (SQLite's own backup API), then prune old copies."""
    path = _db_file()
    if not path or not os.path.exists(path):
        return None
    folder = os.path.join(current_app.config['DATA_PATH'], 'backups')
    os.makedirs(folder, mode=0o700, exist_ok=True)
    target = os.path.join(folder, f'finance-{datetime.now():%Y%m%d-%H%M%S}-{reason}.db')
    src = sqlite3.connect(path)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.chmod(target, 0o600)
    copies = sorted(f for f in os.listdir(folder) if f.startswith('finance-') and f.endswith('.db'))
    for old in copies[:-KEEP_BACKUPS]:
        os.remove(os.path.join(folder, old))
    return target


def _column_default(col):
    """SQL default for a new column: the model's own default when it's a plain
    value, otherwise a neutral value so NOT NULL columns can be added."""
    default = col.default.arg if col.default is not None and not callable(col.default.arg) else None
    if default is None and col.nullable:
        return None
    if default is None:
        if isinstance(col.type, Boolean):
            default = False
        elif isinstance(col.type, (Integer, Float)):
            default = 0
        elif isinstance(col.type, DateTime):
            return "'1970-01-01 00:00:00'"
        else:
            default = ''
    if isinstance(default, bool):
        return '1' if default else '0'
    if isinstance(default, (int, float)):
        return str(default)
    return "'" + str(default).replace("'", "''") + "'"


def missing_columns():
    insp = inspect(db.engine)
    tables = set(insp.get_table_names())
    out = []
    for table in db.metadata.sorted_tables:
        if table.name not in tables:
            continue
        have = {c['name'] for c in insp.get_columns(table.name)}
        out += [(table.name, col) for col in table.columns if col.name not in have]
    return out


def upgrade():
    """Add missing columns and run pending steps. Returns a list of what changed."""
    from .crypto import get_setting, set_setting
    changes = []
    todo = missing_columns()
    version = int(get_setting('schema_version') or 0)
    pending = [s for s in STEPS if s[0] > version]
    if not todo and not pending:
        return changes
    saved = backup()
    if saved:
        current_app.logger.info('Database backed up to %s before upgrading', saved)
    with db.engine.begin() as conn:
        for table, col in todo:
            ddl = f'ALTER TABLE "{table}" ADD COLUMN "{col.name}" {col.type.compile(db.engine.dialect)}'
            default = _column_default(col)
            if default is not None:
                ddl += f' DEFAULT {default}'
            if not col.nullable and default is not None:
                ddl += ' NOT NULL'
            conn.execute(text(ddl))
            changes.append(f'added {table}.{col.name}')
        for number, description, fn in pending:
            fn(conn)
            changes.append(f'step {number}: {description}')
    if pending:
        set_setting('schema_version', str(max(s[0] for s in pending)))
        db.session.commit()
    for c in changes:
        current_app.logger.info('Database upgrade: %s', c)
    return changes
