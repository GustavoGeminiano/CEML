from contextlib import closing
from datetime import date

from ml_inventory.adapters.sqlite import connect_sqlite, migrate_database
from ml_inventory.application import finance


def test_period_projects_bills_without_changing_monthly_books(tmp_path):
    path = tmp_path / "test.db"
    migrate_database(path)
    with closing(connect_sqlite(path)) as conn:
        finance.save_entry(conn, dict(month="2026-10", day="2026-10-10", kind="expense",
                                      origin="aluguel", amount="20,50", description="Aluguel",
                                      recurring="on"))
        before = list(conn.execute("SELECT * FROM finance_entry"))
        result = finance.period_page(conn, date(2026, 12, 1), date(2026, 12, 24))
        assert result["previous_month"] == "07/11/2026 a 30/11/2026"
        assert result["b"]["expenses"] == result["previous"]["expenses"] == 2050
        assert [e["day"] for e in result["entries"]] == ["2026-12-10"]
        assert list(conn.execute("SELECT * FROM finance_entry")) == before
        assert finance.period_page(conn, date(2026, 12, 11), date(2026, 12, 24))["b"]["expenses"] == 0


def test_historical_close_only_flags_substantive_changes():
    old = {"balance": {"revenue": 5000}, "entries": []}
    new = {"balance": {"revenue": 5000, "gross_revenue": 6000}, "entries": []}
    assert not finance._snapshot_changed(old, new)
    new["balance"]["revenue"] -= 1
    assert finance._snapshot_changed(old, new)
