"""A replaced card comes back from the bank as a new account that repeats the old one's
history. Those repeats must not count twice. Fakes only."""
import datetime

import pytest

import reconcile
import repeats
import sync
from tests.fakes import FakePlaid, FakeSupabase

USER = "u1"
CTX = {"memory": {}, "rules": [], "income_id": None}
OLD, NEW = "2026-01-01T00:00:00+00:00", "2026-06-20T00:00:00+00:00"


def _acct(id_, active=True, created=OLD, item="item-1", type_="credit"):
    return {"id": id_, "plaid_account_id": f"p-{id_}", "plaid_item_id": item, "user_id": USER,
            "type": type_, "is_active": active, "created_at": created}


def _row(acct, n, day, amount, **extra):
    return {"id": f"{acct}-{n}", "plaid_transaction_id": f"pt-{acct}-{n}", "account_id": acct,
            "user_id": USER, "date": f"2026-06-{day:02d}", "amount": amount, "pending": False,
            **extra}


def _db(accounts, txns, items=None):
    return FakeSupabase(tables={
        "plaid_items": items or [{"id": "item-1", "user_id": USER, "institution_id": "ins_1"}],
        "accounts": accounts, "transactions": txns})


def _hide(db, acct="new", item="item-1"):
    return repeats.hide_repeats(
        db, USER, item, [r for r in db.rows("transactions") if r["account_id"] == acct])


def _visible(db, acct="new"):
    return [r["id"] for r in db.rows("transactions") if r["account_id"] == acct and not r["hidden"]]


CARDS = [_acct("old", active=False), _acct("new", created=NEW)]
HISTORY = [_row("old", i, i, 10.0 + i) for i in range(1, 11)]
REPEATS = [_row("new", i, i, 10.0 + i) for i in range(1, 11)]


def test_repeats_of_a_replaced_card_are_hidden_and_not_counted():
    db = _db(CARDS, HISTORY + REPEATS + [_row("new", 99, 25, 5.0)])
    assert _hide(db) == 10
    assert _visible(db) == ["new-99"]
    assert all(r["exclude_from_totals"] for r in db.rows("transactions") if r["hidden"])
    assert len(_visible(db, "old")) == 10


def test_each_old_transaction_hides_only_one_new_one():
    # Two identical coffees on the new card, only one on the old.
    db = _db(CARDS, HISTORY + REPEATS + [_row("new", 99, 3, 13.0)])
    assert _hide(db) == 10
    assert len(_visible(db)) == 1


def test_already_hidden_repeats_use_up_their_match():
    done = [{**r, "hidden": True, "exclude_from_totals": True} for r in REPEATS]
    db = _db(CARDS, HISTORY + done + [_row("new", 99, 3, 13.0)])
    assert _hide(db) == 0
    assert _visible(db) == ["new-99"]


def test_a_different_card_with_a_few_coincidences_is_left_alone():
    own = [_row("new", 50 + i, i, 500.0 + i) for i in range(1, 11)]
    db = _db(CARDS, HISTORY + REPEATS[:6] + own)
    assert _hide(db) == 0


def test_too_few_matches_to_be_sure():
    db = _db(CARDS, HISTORY + REPEATS[:3])
    assert _hide(db) == 0


@pytest.mark.parametrize("accounts,items", [
    # both cards open at the same login
    ([_acct("old"), _acct("new", created=NEW)], None),
    # not the same kind of account
    ([_acct("old", active=False, type_="depository"), _acct("new", created=NEW)], None),
    # the receiving account is the older one
    ([_acct("old", active=False, created=NEW), _acct("new", created=OLD)], None),
    # another bank
    ([_acct("old", item="item-2"), _acct("new", created=NEW)],
     [{"id": "item-1", "user_id": USER, "institution_id": "ins_1"},
      {"id": "item-2", "user_id": USER, "institution_id": "ins_2"}]),
    # banks we can't identify
    ([_acct("old", item="item-2"), _acct("new", created=NEW)],
     [{"id": "item-1", "user_id": USER, "institution_id": None},
      {"id": "item-2", "user_id": USER, "institution_id": None}]),
])
def test_accounts_that_are_not_a_replacement_are_left_alone(accounts, items):
    db = _db(accounts, HISTORY + REPEATS, items)
    assert _hide(db) == 0


def test_same_bank_linked_again_as_a_new_connection():
    db = _db([_acct("old", item="item-2"), _acct("new", created=NEW)], HISTORY + REPEATS,
             [{"id": "item-1", "user_id": USER, "institution_id": "ins_1"},
              {"id": "item-2", "user_id": USER, "institution_id": "ins_1"}])
    assert _hide(db) == 10


def test_unhidden_by_the_user_stays_visible_on_a_later_full_resync():
    old_import = [{**r, "created_at": "2026-06-20"} for r in REPEATS]
    db = _db(CARDS, HISTORY + old_import)
    assert _hide(db) == 0


def test_large_histories_are_read_in_full():
    days = [datetime.date(2024, 1, 1) + datetime.timedelta(days=i // 4) for i in range(2300)]
    def rows(acct):
        return [{**_row(acct, i, 1, 1.0 + i), "date": d.isoformat()} for i, d in enumerate(days)]
    db = _db(CARDS, rows("old") + rows("new"))
    assert _hide(db) == 2300


def _plaid_txn(i):
    return {"transaction_id": f"x{i}", "account_id": "p-new", "date": f"2026-06-{i:02d}",
            "amount": 10.0 + i, "pending": False, "name": "SHOP", "merchant_name": "Shop"}


def _live_db():
    db = _db(CARDS, HISTORY)
    db.rows("plaid_items")[0].update(
        plaid_item_id="p-item", access_token="tok", cursor=None, is_active=True, is_syncing=False)
    return db


def test_sync_hides_repeats_across_pages():
    db = _live_db()
    acct = {"account_id": "p-new", "name": "Card", "type": "credit", "balances": {"current": 1.0}}
    pages = [{"added": [_plaid_txn(i) for i in r], "modified": [], "removed": [],
              "next_cursor": "c", "has_more": more}
             for r, more in ((range(1, 6), True), (range(6, 11), False))]
    sync.sync_item(FakePlaid([acct], pages), db, db.rows("plaid_items")[0], CTX,
                   sync._new_stats(), USER)
    new = [r for r in db.rows("transactions") if r["plaid_transaction_id"].startswith("x")]
    assert len(new) == 10 and all(r["hidden"] and r["exclude_from_totals"] for r in new)


def test_reconcile_hides_repeats_it_fills_in():
    # Reconcile can be first to add them when the sync before it failed.
    db = _live_db()
    page = {"added": [_plaid_txn(i) for i in range(1, 11)], "modified": [], "removed": [],
            "next_cursor": "c", "has_more": False}
    reconcile.reconcile_item(FakePlaid([], [page]), db, db.rows("plaid_items")[0], CTX, USER)
    new = [r for r in db.rows("transactions") if r["plaid_transaction_id"].startswith("x")]
    assert len(new) == 10 and all(r["hidden"] for r in new)
