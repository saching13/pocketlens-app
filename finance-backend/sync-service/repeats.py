"""Hide transactions a bank sends again when it replaces an account.

When a card is replaced, Plaid returns a new account that repeats the old card's history
under new transaction ids. The old account's rows stay (they hold the user's edits), so the
repeats would count twice. They are hidden rather than skipped or deleted: reconcile.py
would add them back, and the user can unhide one.
"""
import datetime
import logging
from collections import Counter

logger = logging.getLogger('repeats')

PAGE = 1000
UPDATE_CHUNK = 100       # ids travel in the URL
MIN_MATCHES = 5          # fewer could be coincidence
MIN_MATCH_SHARE = 0.8    # of the new account's rows in the period both accounts cover


def _key(row):
    return row['date'], round(float(row['amount']), 2)


def _rows_since(supabase, account_id, start):
    rows = []
    while True:
        page = supabase.table('transactions') \
            .select('id, plaid_transaction_id, date, amount, hidden, created_at') \
            .eq('account_id', account_id).gte('date', start) \
            .order('id').range(len(rows), len(rows) + PAGE - 1).execute().data
        rows.extend(page)
        if len(page) < PAGE:
            return rows


def _replaced_accounts(supabase, user_id, item_id) -> dict:
    """{account id: [ids of older accounts it may replace]} for this item's active accounts.

    Same bank and type, and either closed or from another connection to that bank."""
    accounts = supabase.table('accounts') \
        .select('id, type, is_active, created_at, plaid_item_id').eq('user_id', user_id).execute().data
    banks = {i['id']: i.get('institution_id') for i in supabase.table('plaid_items')
             .select('id, institution_id').eq('user_id', user_id).execute().data}

    def replaces(new, old):
        if old.get('type') != new.get('type') \
                or (old.get('created_at') or '') >= (new.get('created_at') or ''):
            return False
        if old['plaid_item_id'] == item_id:
            return not old['is_active']
        return banks.get(item_id) is not None and banks.get(old['plaid_item_id']) == banks[item_id]

    return {new['id']: [old['id'] for old in accounts if replaces(new, old)]
            for new in accounts if new['plaid_item_id'] == item_id and new['is_active']}


def hide_repeats(supabase, user_id, item_id, added) -> int:
    """Hide the rows just added that repeat a replaced account's transactions.

    added: the rows this run received, with account_id, plaid_transaction_id and date. Run it
    before transfer detection and alerts, so neither acts on a repeat. Returns how many."""
    if not added:
        return 0
    # A full re-sync replays old rows. Leave those alone: the user may have unhidden one.
    recent = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    received = {r['plaid_transaction_id'] for r in added}
    hidden = 0
    for new_id, old_ids in _replaced_accounts(supabase, user_id, item_id).items():
        dates = [str(r['date']) for r in added if r['account_id'] == new_id]
        for old_id in old_ids if dates else ():
            old = _rows_since(supabase, old_id, min(dates))
            if not old:
                continue
            first, last = min(r['date'] for r in old), max(r['date'] for r in old)
            new = [r for r in _rows_since(supabase, new_id, first) if r['date'] <= last]
            unmatched = Counter(map(_key, old))
            matched = []
            for row in sorted(new, key=lambda r: not r['hidden']):  # hidden earlier: match first
                if unmatched[_key(row)] > 0:
                    unmatched[_key(row)] -= 1
                    matched.append(row)
            if len(matched) < MIN_MATCHES or len(matched) < MIN_MATCH_SHARE * len(new):
                continue
            ids = [r['id'] for r in matched if not r['hidden']
                   and r['plaid_transaction_id'] in received and str(r['created_at']) >= recent]
            for i in range(0, len(ids), UPDATE_CHUNK):
                supabase.table('transactions') \
                    .update({'hidden': True, 'exclude_from_totals': True}) \
                    .in_('id', ids[i:i + UPDATE_CHUNK]).execute()
            hidden += len(ids)
    if hidden:
        logger.info('hid repeats from a replaced account', extra={'item_id': item_id, 'rows': hidden})
    return hidden
