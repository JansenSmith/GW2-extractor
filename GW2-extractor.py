import pandas as pd
from gw2api import GuildWars2Client
from requests.exceptions import HTTPError, RequestException
import time
import argparse
import sys
import os

def display_readme():
    readme_path = os.path.join(os.path.dirname(__file__), 'README.md')
    try:
        with open(readme_path, 'r') as f:
            print(f.read())
    except FileNotFoundError:
        print("README.md not found. Please ensure README.md exists in the same directory.")
        print("\nThis script is designed to be called with arguments from other scripts.")
        print("Run with --help for argument details.")


TP_FEE_MULTIPLIER = 0.85  # 5% listing fee + 10% exchange fee, both taken out of the seller's cut
NO_VALUE_SOURCE = '-'

# Currency ids, from /v2/currencies. Not item ids - the two namespaces share the
# integers and most of them mean different things in each.
COIN_CURRENCY_ID = 1
GEM_CURRENCY_ID = 4

# /v2/commerce/exchange/gems refuses quantity 1 with 'too few gems' and quantity 0
# with 'ErrBadParam'. Measured 2026-12-23; 2 is the smallest it will answer.
GEM_EXCHANGE_MINIMUM = 2

# Column order is part of the output contract - mom's sheet formulas point at positions.
COLUMNS = ['Account Name', 'Character Name', 'Amount', 'Item ID',
           'Item Name', 'Value', 'Source', 'Description']


def read_api_keys(path):
    """Read one key per line, ignoring blanks, comments, and anything after a comma.
    A trailing label like 'KEY,jazz' is a note to self, not part of the key - sending it
    whole is what caused a 401 in June."""
    keys = []
    with open(path, 'r') as opened_api_file:
        for line in opened_api_file:
            line = line.split('#', 1)[0]
            key = line.split(',', 1)[0].strip()
            if key:
                keys.append(key)
    return keys


def read_item_ids(path):
    """Read one item id per line, tolerantly. This is the file mom actually edits.

    Notepad on Windows writes a UTF-8 BOM, which used to crash the run with a bare
    ValueError; `utf-8-sig` eats it. Duplicates are dropped because the character loop
    iterates this list directly, so a copy-pasted id silently doubled its rows on every
    character. A line that is not a number is reported and skipped rather than killing
    the run - mom gets a report plus a warning instead of a traceback and nothing."""
    ids = []
    seen = set()
    with open(path, 'r', encoding='utf-8-sig') as opened_item_file:
        for lineno, line in enumerate(opened_item_file, 1):
            text = line.split('#', 1)[0].strip()
            if not text:
                continue
            try:
                oo = int(text)
            except ValueError:
                print(f"WARNING: {path} line {lineno}: '{text}' is not an item id, skipping it")
                continue
            if oo not in seen:
                seen.add(oo)
                ids.append(oo)
    return ids


def batch_get_items(gg, item_ids, chunk_size=200):
    items_dict = {}
    unique_ids = list({int(i) for i in item_ids})
    for i in range(0, len(unique_ids), chunk_size):
        chunk = unique_ids[i:i + chunk_size]
        if not chunk:
            continue
        items = gg.items.get(ids=chunk)
        for item in items:
            items_dict[item['id']] = item
    return items_dict


def batch_get_prices(gg, item_ids, chunk_size=200):
    prices = {}
    unique_ids = list({int(i) for i in item_ids})
    for i in range(0, len(unique_ids), chunk_size):
        chunk = unique_ids[i:i + chunk_size]
        if not chunk:
            continue
        try:
            for entry in gg.commerceprices.get(ids=chunk):
                prices[entry['id']] = entry
        except HTTPError as e:
            # Untradable ids are left out of the reply. A chunk where nothing at all is
            # tradable 404s instead, which is not a failure - those items just have no price.
            if e.response is not None and e.response.status_code == 404:
                continue
            print(f"WARNING: price lookup failed for {len(chunk)} items, leaving them unpriced: {e}")
    return prices


def get_gem_rate(gg, gem_balance):
    """Coins she would be paid for one gem, priced at the size of her own balance.

    The exchange rate moves with quantity, so asking for her balance gives the rate
    she would actually get rather than a sample one. This is the *selling* direction -
    what the Black Lion pays her for gems - which is the same side of the spread the
    item rows use. Buying gems costs about 46% more per gem; that number answers a
    different question and is not what the Value column means.

    Returns None rather than raising, for *any* request failure - a bad status, a
    dropped connection, a timeout. One blank gem row is worth far less than the whole
    run, and this call is the only reason a wallet fetch touches the network twice.

    Deliberately wider than the price lookup above, which catches status errors only.
    That one unprices up to 200 items per failed chunk, and a report that quietly
    shows 200 tradable items as having no price looks complete while being wrong -
    there, dying is the better failure. Here the blast radius is a single cell.
    """
    if gem_balance < GEM_EXCHANGE_MINIMUM:
        return None
    try:
        reply = gg.commerceexchangegems.get(quantity=gem_balance)
    except RequestException as e:
        print(f"WARNING: gem exchange rate lookup failed, leaving the gem row unvalued: {e}")
        return None
    rate = reply.get('coins_per_gem', 0)
    return rate if rate > 0 else None


def format_coin(copper):
    # 1 gold is exactly 10000 copper, so gold as a 4-decimal number reads off as gold.silver+copper
    return f"{copper / 10000:.4f}"


def item_value(oo, bound, items_dict, prices):
    """First rung that applies wins. A bound copy cannot be listed on the trading post,
    but a merchant will still buy it, so binding demotes a row rather than emptying it."""
    ii = items_dict.get(oo, {})
    pp = prices.get(oo)
    if not bound and pp and pp['sells']['unit_price'] > 0:
        return format_coin(pp['sells']['unit_price'] * TP_FEE_MULTIPLIER), 'TP'
    vendor_value = ii.get('vendor_value', 0)
    if vendor_value > 0 and 'NoSell' not in ii.get('flags', []):
        return format_coin(vendor_value), 'Vendor'
    return '', NO_VALUE_SOURCE


def currency_value(cid, gem_rate=None):
    """What one unit of a wallet currency is worth in gold, where that is knowable.

    Only two of them are. Coin *is* copper, and the Value column is per unit, so one
    coin is a ten-thousandth of a gold. Gem has a published exchange rate. Every other
    currency - karma, laurels, the skirmish ticket, unbound and volatile magic,
    research notes - buys things, but nothing the API publishes says what in coin:
    /v2/currencies carries no value field and /v2/vendors is switched off. Those stay
    blank rather than carrying a hand-written guess. Decided 2026-12-23.
    """
    if cid == COIN_CURRENCY_ID:
        return format_coin(1), 'Coin'
    if cid == GEM_CURRENCY_ID and gem_rate:
        return format_coin(gem_rate), 'Exchange'
    return '', NO_VALUE_SOURCE


def append_item(result, jj, vv, ww, oo, items_dict, prices, bound, verbosity):
    ii = items_dict.get(oo, {})
    nn = ii.get('name', '')
    dd = ii.get('description', '')
    xx, zz = item_value(oo, bound, items_dict, prices)
    if verbosity:
        print("Adding element:", [jj, vv, ww, oo, nn, xx, zz, dd])
    result.append([jj, vv, ww, oo, nn, xx, zz, dd])


# takes in a results list, account name, nominal character name, a list of inventory entries,
# and a pre-fetched items dict. returns the results list with the contained items added.
# id_filter, when given, limits the entries to those item ids.
def search_list(result, jj, vv, ll, items_dict, prices, verbosity, id_filter=None):
    for item in ll:
        if item:
            oo = item['id']
            if id_filter is not None and oo not in id_filter:
                continue
            ww = item['count']
            append_item(result, jj, vv, ww, oo, items_dict, prices, bool(item.get('binding')), verbosity)
    return result

def get_value(wallet, id):
    for item in wallet:
        if item['id'] == id:
            return item['value']
    return 0


def build_rows(account_name, inv_groups, char_invs, items_dict, prices, item_ids,
               id_filter=None, dump_all=False, wallet=None, currencies=None,
               gem_rate=None, hide_empty=False, verbosity=False):
    """Turn one account's already-fetched data into CSV rows.

    Pure: no API calls, no file IO, no clock. Everything that decides what lands in
    the spreadsheet lives here, which is what makes the filtering testable without a
    key - see `tests/test_build_rows.py`.

    account_name: as reported by /v2/account, used in the first column
    inv_groups:   list of (section label, inventory entries) for shared/materials/bank
    char_invs:    list of (character name, inventory payload or None for a failed fetch)
    item_ids:     the ids the caller asked for, in their original order
    id_filter:    set of those ids, or None to leave every row in
    dump_all:     True for --get-unfiltered; emits every character item rather than
                  one row per requested id. Not the same as `id_filter is None`:
                  with neither flag given, storage is dumped whole but the character
                  loop has no ids to walk and so contributes nothing.
    wallet/currencies: the two /v2 wallet payloads, or None to leave the wallet out
    gem_rate:     coins per gem from the exchange, or None to leave the gem row blank.
                  Passed in rather than fetched, because this function makes no calls.
    hide_empty:   drop rows whose Amount is 0. The filtered character loop emits a row
                  per requested id per character whether or not that character holds
                  any, so a hunt across 40 characters is mostly zeros; this turns the
                  report into just the characters that have some. Off by default,
                  because a zero row is also how you see who has *none*.
    """
    rows = []

    for vv, inv in inv_groups:
        search_list(rows, account_name, vv, inv, items_dict, prices, verbosity, id_filter)

    if wallet is not None and currencies is not None:
        vv = account_name + '.wallet'
        for ccc in currencies:
            oo = ccc['id']
            ww = get_value(wallet, oo)
            nn = ccc['name']
            dd = ccc.get('description', '')
            if nn:
                # Currencies are not items, so item_value cannot be asked - a wallet id
                # is a different namespace sharing the same column. Coin and Gem have a
                # live number; the rest have none anywhere.
                xx, zz = currency_value(oo, gem_rate)
                if verbosity:
                    print("Adding element:", [account_name, vv, ww, oo, nn, xx, zz, dd])
                rows.append([account_name, vv, ww, oo, nn, xx, zz, dd])

    for vv, ss in char_invs:
        if ss is None:
            continue
        if dump_all:
            for bag in ss['bags']:
                if bag:
                    for item in bag.get('inventory', []):
                        if isinstance(item, dict) and item:
                            append_item(rows, account_name, vv, item['count'], item['id'],
                                        items_dict, prices, bool(item.get('binding')), verbosity)
        else:
            for ooo in item_ids:
                qq = [d for bag in ss['bags'] if bag for d in bag.get('inventory', []) if isinstance(d, dict) and d['id'] == ooo]
                ww = sum(d['count'] for d in qq)
                # One unbound copy means the trading post price is reachable for this row
                bound = bool(qq) and all(d.get('binding') for d in qq)
                append_item(rows, account_name, vv, ww, ooo, items_dict, prices, bound, verbosity)

    if hide_empty:
        rows = drop_empty(rows)

    return rows


def drop_empty(rows):
    """Rows with an Amount of 0. Applied to the finished rows rather than at each
    append site, so it catches zero-balance wallet currencies in a full dump as well as
    the characters who hold none of a hunted item. --verbose still traces every row
    collected, including the ones dropped here."""
    return [row for row in rows if row[2] != 0]


def wallet_first(rows):
    """Wallet currencies to the top - they are the account-wide totals, read at a
    glance, and they do not belong buried between storage and character rows. Across
    several accounts this groups every wallet together rather than one block per
    account."""
    wallet_rows = [row for row in rows if str(row[1]).endswith('.wallet')]
    other_rows = [row for row in rows if not str(row[1]).endswith('.wallet')]
    return wallet_rows + other_rows


def main():
    parser = argparse.ArgumentParser(description='GW2 Item Extractor - Workhorse script')
    parser.add_argument('--api-keys', nargs='+', default=['api_keys.txt'], help='API key(s) or path to API keys file')
    parser.add_argument('--output', type=str, default='GW2_data_output.csv', help='Output CSV filename')
    parser.add_argument('--item-ids', nargs='+', help='Item ID(s) or path to item IDs file')
    parser.add_argument('--get-shared', action='store_true', help='Get shared inventory')
    parser.add_argument('--get-materials', action='store_true', help='Get materials storage')
    parser.add_argument('--get-bank', action='store_true', help='Get bank storage')
    parser.add_argument('--get-wallet', action='store_true', help='Get wallet currencies')
    parser.add_argument('--get-unfiltered', action='store_true', help='Get ALL items, ignore item-ids filter')
    parser.add_argument('--hide-empty', action='store_true', help='Drop rows with an Amount of 0')
    parser.add_argument('--verbose', action='store_true', help='Enable verbose output')

    # If no arguments provided, display README
    if len(sys.argv) == 1:
        display_readme()
        sys.exit(0)

    args = parser.parse_args()

    # Set flags
    get_shared = args.get_shared
    get_materials = args.get_materials
    get_bank = args.get_bank
    get_wallet = args.get_wallet
    get_unfiltered = args.get_unfiltered
    hide_empty = args.hide_empty
    verbosity = args.verbose

    # Load item IDs if provided
    item_ids = []
    if args.item_ids:
        # Check if it's a file path (single argument that exists as file)
        if len(args.item_ids) == 1 and os.path.isfile(args.item_ids[0]):
            item_ids = read_item_ids(args.item_ids[0])
            if not item_ids:
                print(f"ERROR: no item ids found in {args.item_ids[0]}")
                sys.exit(1)
        else:
            # Treat as direct item IDs
            item_ids = [int(id) for id in args.item_ids]

    # Load API keys - can be file path or direct keys
    if len(args.api_keys) == 1 and os.path.isfile(args.api_keys[0]):
        # It's a file path
        api_keys = read_api_keys(args.api_keys[0])
        if not api_keys:
            print(f"ERROR: no API keys found in {args.api_keys[0]}")
            sys.exit(1)
    else:
        # Treat as direct API key(s)
        api_keys = args.api_keys

    # When the caller asked for specific items, that applies everywhere - storage
    # included, not just characters. It does not depend on the account, so work it
    # out once.
    id_filter = set(item_ids) if (item_ids and not get_unfiltered) else None

    # Currencies are not items. A wallet row carries a *currency* id in the Item ID
    # column, and the two namespaces overlap - 4 is both Gem and Assassin Transform
    # Weapon - so there is no honest way to apply an item filter to the wallet. A
    # filtered report therefore leaves the wallet out rather than padding itself with
    # every currency in the game, which is what made a one-item report unreadable.
    if get_wallet and id_filter is not None:
        print("NOTE: --get-wallet ignored because --item-ids was given - currencies are "
              "not items. Run with --get-unfiltered for wallet totals.")
        get_wallet = False

    result = []
    prices = {}            # item id -> trading post price, shared across accounts
    priced_ids = set()     # ids already looked up, tradable or not
    gem_rates = {}         # gem balance -> coins per gem; the rate moves with quantity,
                           # so it is keyed by balance rather than fetched per account
    for aaa in api_keys:
        gg = GuildWars2Client(api_key=aaa)
        jj = gg.account.get()['name']

        # Phase 1: fetch account-level inventories
        inv_groups = []
        if get_shared:
            inv_groups.append((jj + '.shared', gg.accountinventory.get()))
        if get_materials:
            inv_groups.append((jj + '.materials', gg.accountmaterials.get()))
        if get_bank:
            inv_groups.append((jj + '.bank', gg.accountbank.get()))

        # Phase 2: fetch character inventories with retry
        char_invs = []
        cc = gg.characters.get()
        for vv in cc:
            max_retries = 3
            retry_delay = 2  # seconds
            ss = None
            for attempt in range(max_retries):
                try:
                    ss = gg.charactersinventory.get(vv)
                    break
                except HTTPError as e:
                    if e.response.status_code == 500:
                        if attempt < max_retries - 1:
                            wait_time = retry_delay * (attempt + 1)
                            print(f"500 error on '{vv}', waiting {wait_time}s before retry {attempt + 2}/{max_retries}...")
                            time.sleep(wait_time)
                        else:
                            print(f"ERROR: Failed to get '{vv}' after {max_retries} attempts, skipping.")
                    else:
                        print(f"ERROR: Non-500 error on '{vv}': {e}")
                        break
            char_invs.append((vv, ss))

        # Phase 3: collect every item id we'll need to render.
        all_ids = set()
        for _, inv in inv_groups:
            for item in inv:
                if item and (id_filter is None or item['id'] in id_filter):
                    all_ids.add(item['id'])
        for _, ss in char_invs:
            if ss is None:
                continue
            for bag in ss['bags']:
                if bag:
                    for item in bag.get('inventory', []):
                        if isinstance(item, dict) and item:
                            if id_filter is None or item['id'] in id_filter:
                                all_ids.add(item['id'])
        if not get_unfiltered:
            all_ids.update(item_ids)

        # Phase 4: one batched item lookup, then one batched price lookup
        items_dict = batch_get_items(gg, all_ids)
        unpriced = all_ids - priced_ids
        if unpriced:
            prices.update(batch_get_prices(gg, unpriced))
            priced_ids |= unpriced

        # Phase 5: fetch the wallet, if asked, then hand everything to build_rows
        wallet = None
        all_currencies = None
        gem_rate = None
        if get_wallet:
            wallet = gg.accountwallet.get()
            all_currencies = gg.currencies.get(ids=gg.currencies.get())
            gem_balance = get_value(wallet, GEM_CURRENCY_ID)
            if gem_balance not in gem_rates:
                gem_rates[gem_balance] = get_gem_rate(gg, gem_balance)
            gem_rate = gem_rates[gem_balance]

        account_rows = build_rows(jj, inv_groups, char_invs, items_dict, prices, item_ids,
                                  id_filter=id_filter, dump_all=get_unfiltered,
                                  wallet=wallet, currencies=all_currencies,
                                  gem_rate=gem_rate, verbosity=verbosity)
        if hide_empty:
            # Say how many rows were suppressed, so a short report is not a mystery
            kept = drop_empty(account_rows)
            hidden = len(account_rows) - len(kept)
            print(f"{jj}: kept {len(kept)} of {len(account_rows)} rows, "
                  f"hid {hidden} with an Amount of 0")
            account_rows = kept
        result.extend(account_rows)

    result = wallet_first(result)

    df = pd.DataFrame(result, columns=COLUMNS)

    # Create output directory if it doesn't exist (cross-platform)
    output_dir = os.path.dirname(args.output)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    df.to_csv(args.output, index=False)
    print("Saved to:", args.output)

if __name__ == '__main__':
    main()
