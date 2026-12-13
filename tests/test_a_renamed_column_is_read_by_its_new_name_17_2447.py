"""§17.2447 — the schema gate follows renames and drops in a job's migrations, in order.

Before: `tables_in_code` read only create_table/add_column and CREATE/ALTER .. ADD, so after
`op.alter_column('orders', 'qty', new_column_name='quantity')` a correct `INSERT INTO orders (id, quantity)` was refused
"orders has no column quantity (it has id, qty, status)" on every attempt.
"""
from app.modules import engine_schema as es

REV1 = '''```python
import sqlalchemy as sa
from alembic import op


def upgrade():
    op.create_table("orders", sa.Column("id", sa.Integer, primary_key=True), sa.Column("qty", sa.Integer),
                    sa.Column("status", sa.Text), sa.Column("note", sa.Text))
    op.create_table("fills", sa.Column("id", sa.Integer), sa.Column("px", sa.Numeric))
```'''
REV2 = '''```python
from alembic import op


def upgrade():
    op.alter_column("orders", "qty", new_column_name="quantity")
    op.drop_column("orders", "note")
    op.rename_table("fills", "executions")
    with op.batch_alter_table("audit") as b:
        b.add_column(None)
```'''
REV3 = '''```sql
CREATE TABLE audit_log (id int, msg text, legacy text);
ALTER TABLE audit_log RENAME COLUMN msg TO message;
ALTER TABLE audit_log DROP COLUMN IF EXISTS legacy;
ALTER TABLE audit_log RENAME TO events;
```'''


def test_renames_and_drops_are_followed_in_order():
    t = es.tables_in_code([REV1, REV2, REV3])
    assert t["orders"] == {"id", "quantity", "status"}
    assert "fills" not in t and t["executions"] == {"id", "px"}
    assert t["audit"] is None                                    # a batch op the reader cannot interpret: names only
    assert "audit_log" not in t and t["events"] == {"id", "message"}


def test_the_rename_is_not_applied_before_the_create():
    # the same revisions out of order: a rename of a table not yet seen leaves it unknown, never refused
    t = es.tables_in_code([REV2, REV1])
    assert t["orders"] == {"id", "qty", "status", "note"}         # REV1's create, read last, stands
