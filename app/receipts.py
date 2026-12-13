"""Order emails -> items -> category suggestions for the matching charge.

Reads a mailbox over IMAP, read-only (the folder is opened read-only and
messages are fetched with BODY.PEEK, so nothing is marked as read or moved).
Only messages from known stores are looked at, and only the parsed order
(store, date, total, item names and prices) is kept; the email itself isn't.

Store emails change their layout now and then, so parsing is best-effort:
anything that can't be read is skipped, and the Review page shows what was
found so a wrong match is easy to spot before approving.
"""
import email
import email.header
import html
import imaplib
import re
import ssl
import threading
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser

from flask import current_app

from .crypto import get_setting, set_setting
from .extensions import db
from .models import (Category, CategoryHint, ReceiptItem, ReceiptOrder, Transaction, utcnow)

# key: (label, sender domains, how the store shows up on a card statement)
STORES = {
    'amazon': ('Amazon', ('amazon.com',), r'amazon|amzn'),
    'walmart': ('Walmart', ('walmart.com',), r'wal-?mart|wm supercenter'),
    'target': ('Target', ('target.com',), r'\btarget\b'),
    'costco': ('Costco', ('costco.com',), r'costco'),
    'bestbuy': ('Best Buy', ('bestbuy.com',), r'best ?buy'),
    'homedepot': ('Home Depot', ('homedepot.com',), r'home ?depot'),
    'lowes': ("Lowe's", ('lowes.com',), r"lowe'?s"),
    'chewy': ('Chewy', ('chewy.com',), r'chewy'),
    'ebay': ('eBay', ('ebay.com',), r'ebay'),
    'etsy': ('Etsy', ('etsy.com',), r'etsy'),
    'apple': ('Apple', ('apple.com',), r'apple\.com|apple store|itunes'),
    'instacart': ('Instacart', ('instacart.com',), r'instacart'),
    'doordash': ('DoorDash', ('doordash.com',), r'doordash|dd \*'),
    'uber': ('Uber Eats', ('uber.com',), r'uber'),
    'wegmans': ('Wegmans', ('wegmans.com',), r'wegmans'),
    # A photo of a paper receipt, read by Claude: the store's name is in the order's subject
    'photo': ('Receipt photo', (), None),
}
# Stores whose receipts are imported from a file (the bookmark on the Review page)
IMPORT_SOURCES = {'wegmans'}
# Bumped whenever app/bookmarklets/wegmans.js changes: a saved bookmark keeps
# its own copy of the code, so files from an older one are flagged on upload
WEGMANS_BOOKMARK_VERSION = 5
# Catch-all groupings, not real departments: their items are categorized by name
CATCHALL_DEPARTMENTS = {'more departments', 'uncategorized', 'other', 'miscellaneous', 'browse all departments'}

ORDER_SUBJECT = re.compile(r'order|receipt|purchase|ordered|thanks for|thank you for', re.I)
NOT_ORDER = re.compile(r'ship|deliver|out for delivery|arriv|on its way|return|refund|cancel|review|rate your|'
                       r'survey|recommend|deal|sale|% off|password|sign-?in|security|account', re.I)
ORDER_REF = [
    re.compile(r'\b(\d{3}-\d{7}-\d{7})\b'),                                   # Amazon
    re.compile(r'order\s*(?:number|no\.?|#|id)[:\s#]*([A-Z0-9][A-Z0-9-]{5,})', re.I),
]
TOTAL = re.compile(r'(order total|grand total|total charged|amount charged|payment total|total paid|'
                   r'^total|\btotal)\s*:?\s*\$\s?([\d,]+\.\d{2})', re.I | re.M)
TAX = re.compile(r'(?:estimated )?tax(?:es)?(?: to be collected)?\s*:?\s*\$\s?([\d,]+\.\d{2})', re.I)
SHIPPING = re.compile(r'(?:shipping|delivery)(?: & handling| fee)?\s*:?\s*\$\s?([\d,]+\.\d{2})', re.I)
PRICE_AT_END = re.compile(r'^(.*?)\s*\$\s?([\d,]+\.\d{2})\s*$')
QTY = re.compile(r'\b(?:qty|quantity)\s*:?\s*(\d+)\b', re.I)
NOT_ITEM = re.compile(r'total|subtotal|tax|shipping|delivery|discount|savings|promotion|coupon|gift card|'
                      r'reward|points|credit|balance|payment|charged|estimated|order summary|items?:|'
                      r'before tax|you saved|tip|fee|deposit|refund', re.I)


class ReceiptError(Exception):
    pass


# --- reading mail -------------------------------------------------------------

def mail_config():
    return {
        'enabled': get_setting('receipts_enabled') == '1',
        'host': get_setting('imap_host') or 'imap.gmail.com',
        'user': get_setting('imap_user') or '',
        'password': get_setting('imap_password') or '',
        'folder': get_setting('imap_folder') or '[Gmail]/All Mail',
    }


def _connect(cfg):
    if not (cfg['host'] and cfg['user'] and cfg['password']):
        raise ReceiptError('Mail server, address and app password are needed.')
    try:
        conn = imaplib.IMAP4_SSL(cfg['host'], 993, ssl_context=ssl.create_default_context(), timeout=30)
    except OSError as e:
        raise ReceiptError(f"Couldn't connect to {cfg['host']}: {e}")
    try:
        conn.login(cfg['user'], cfg['password'])
    except imaplib.IMAP4.error:
        raise ReceiptError('The mail server refused the sign-in. With Gmail, use an App Password '
                           '(Google account → Security → 2-Step Verification → App passwords).')
    folder = cfg['folder']
    typ, _ = conn.select(f'"{folder}"', readonly=True)
    if typ != 'OK':
        conn.logout()
        raise ReceiptError(f'There is no mail folder called "{folder}".')
    return conn


def test_connection(cfg):
    conn = _connect(cfg)
    try:
        since = (date.today() - timedelta(days=30)).strftime('%d-%b-%Y')
        found = 0
        for _, (_, domains, _) in STORES.items():
            for d in domains:
                typ, data = conn.uid('SEARCH', None, 'SINCE', since, 'FROM', f'"{d}"')
                if typ == 'OK' and data and data[0]:
                    found += len(data[0].split())
        return found
    finally:
        conn.logout()


def _sender_store(sender):
    """The store whose domain the From address is at (or a subdomain of it).
    Lookalikes such as amazon.com.example.net don't count."""
    addr = parseaddr(sender or '')[1].lower()
    domain = addr.rpartition('@')[2]
    for key, (_, domains, _) in STORES.items():
        if any(domain == d or domain.endswith('.' + d) for d in domains):
            return key
    return None


def _authenticated(head, store):
    """Gmail records whether the sender's domain signed the message (DKIM).
    When that result is present it has to pass for the store's domain, so a
    spoofed 'Amazon' email is ignored."""
    results = ' '.join(head.get_all('Authentication-Results') or []).lower()
    if not results:
        return True  # this mail provider doesn't record it
    domains = STORES[store][1]
    return any(re.search(rf'dkim=pass[^;]*header\.(?:d|i)=@?(?:[\w-]+\.)*{re.escape(d)}(?![\w.-])', results)
               for d in domains)


class _Text(HTMLParser):
    BLOCK = {'br', 'p', 'div', 'tr', 'li', 'h1', 'h2', 'h3', 'h4', 'table', 'section'}

    def __init__(self):
        super().__init__()
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ('style', 'script', 'head'):
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append('\n')
        elif tag == 'td':
            self.out.append('  ')

    def handle_endtag(self, tag):
        if tag in ('style', 'script', 'head'):
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            self.out.append('\n')

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(markup):
    parser = _Text()
    parser.feed(markup)
    text = html.unescape(''.join(parser.out)).replace('\xa0', ' ')
    lines = [' '.join(line.split()) for line in text.splitlines()]
    return '\n'.join(line for line in lines if line)


def message_text(msg):
    plain = htm = None
    for part in msg.walk():
        ctype = part.get_content_type()
        if part.get_content_maintype() == 'multipart' or part.get('Content-Disposition', '').startswith('attachment'):
            continue
        try:
            payload = part.get_payload(decode=True).decode(part.get_content_charset() or 'utf-8', errors='replace')
        except (AttributeError, LookupError):
            continue
        if ctype == 'text/plain' and plain is None:
            plain = payload
        elif ctype == 'text/html' and htm is None:
            htm = payload
    # Store emails' HTML usually has the item table; plain text is often a stub
    if htm:
        return html_to_text(htm)
    return '\n'.join(' '.join(line.split()) for line in (plain or '').splitlines() if line.strip())


def _cents(text):
    return int(round(float(text.replace(',', '')) * 100))


def parse_order(text, store, subject='', when=None):
    """Pull the order out of an email's text. Returns a dict or None."""
    totals = TOTAL.findall(text)
    if not totals:
        return None
    # Prefer an explicit order/grand total; otherwise the last "total" in the email
    preferred = [v for label, v in totals if re.match(r'order total|grand total|total charged|amount charged|payment total|total paid', label, re.I)]
    total = _cents((preferred or [v for _, v in totals])[-1])
    if total <= 0:
        return None
    ref = None
    for pattern in ORDER_REF:
        m = pattern.search(text) or pattern.search(subject or '')
        if m:
            ref = m.group(1)
            break
    tax = TAX.search(text)
    ship = SHIPPING.search(text)

    items, lines = [], text.splitlines()
    for i, line in enumerate(lines):
        m = PRICE_AT_END.match(line)
        if not m:
            continue
        name = m.group(1).strip(' -–:|')
        price = _cents(m.group(2))
        if not name or len(name) < 4:
            # Price on its own line: the item name is usually the line above
            prev = lines[i - 1].strip() if i else ''
            if prev and not PRICE_AT_END.match(prev):
                name = prev
        name = QTY.sub('', name).strip(' -–:|,')
        if not name or NOT_ITEM.search(name) or price <= 0 or price > total * 1.05 or len(name) > 250:
            continue
        qty_m = QTY.search(line) or (QTY.search(lines[i + 1]) if i + 1 < len(lines) else None)
        items.append({'name': name[:300], 'quantity': int(qty_m.group(1)) if qty_m else 1, 'price': price})
        if len(items) >= 40:
            break
    # Drop duplicates (the same item often appears in a summary and a detail table)
    seen, unique = set(), []
    for it in items:
        k = (it['name'].lower(), it['price'])
        if k not in seen:
            seen.add(k)
            unique.append(it)
    return {'store': store, 'order_ref': ref, 'total': total, 'items': unique,
            'tax': _cents(tax.group(1)) if tax else None,
            'shipping': _cents(ship.group(1)) if ship else None,
            'order_date': (when or datetime.now(timezone.utc)).date(), 'subject': (subject or '')[:300]}


def fetch(days=None):
    """Read new order emails. Returns the number of orders saved."""
    cfg = mail_config()
    if not cfg['enabled']:
        return 0
    last = get_setting('receipts_last_fetch')
    if days is None:
        days = 60
        if last:
            try:
                days = max(3, (date.today() - date.fromisoformat(last[:10])).days + 3)
            except ValueError:
                pass
    since = (date.today() - timedelta(days=days)).strftime('%d-%b-%Y')
    known = {m for (m,) in db.session.query(ReceiptOrder.message_id)}
    saved = 0
    conn = _connect(cfg)
    try:
        uids = []
        for key, (_, domains, _) in STORES.items():
            for d in domains:
                typ, data = conn.uid('SEARCH', None, 'SINCE', since, 'FROM', f'"{d}"')
                if typ == 'OK' and data and data[0]:
                    uids += data[0].split()
        for uid in dict.fromkeys(uids):
            typ, data = conn.uid('FETCH', uid, '(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID SUBJECT FROM DATE AUTHENTICATION-RESULTS)])')
            if typ != 'OK' or not data or not isinstance(data[0], tuple):
                continue
            head = email.message_from_bytes(data[0][1])
            mid = (head.get('Message-ID') or f'uid-{uid.decode()}').strip()[:300]
            subject = str(email.header.make_header(email.header.decode_header(head.get('Subject', ''))))
            if mid in known or not ORDER_SUBJECT.search(subject) or NOT_ORDER.search(subject):
                continue
            store = _sender_store(head.get('From'))
            if not store or not _authenticated(head, store):
                continue
            typ, data = conn.uid('FETCH', uid, '(BODY.PEEK[])')
            if typ != 'OK' or not data or not isinstance(data[0], tuple):
                continue
            msg = email.message_from_bytes(data[0][1])
            try:
                when = parsedate_to_datetime(head.get('Date'))
            except (TypeError, ValueError):
                when = None
            order = parse_order(message_text(msg), store, subject, when)
            known.add(mid)
            if not order:
                continue
            row = ReceiptOrder(message_id=mid, **{k: v for k, v in order.items() if k != 'items'})
            for it in order['items']:
                row.items.append(ReceiptItem(**it))
            db.session.add(row)
            saved += 1
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass
    set_setting('receipts_last_fetch', date.today().isoformat())
    db.session.commit()
    return saved


# --- receipts imported from a file --------------------------------------------

def _money(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or abs(value) > 1e6:
        raise ReceiptError(f'{what} is not an amount.')
    return int(round(value * 100))


def import_receipts(data):
    """Save receipts from the import file (made by the bookmark on the store's
    site). Returns (new, already imported). Format:
    {"source": "wegmans", "receipts": [{"id", "date": "YYYY-MM-DD", "total",
      "tax", "store", "items": [{"name", "price", "quantity", "department"}]}]}
    with amounts in dollars and each item's price for the whole line."""
    if not isinstance(data, dict) or data.get('source') not in IMPORT_SOURCES:
        raise ReceiptError("This isn't a receipts file from the import bookmark.")
    rows = data.get('receipts')
    if not isinstance(rows, list) or len(rows) > 1000:
        raise ReceiptError('The file has no list of receipts.')
    source = data['source']
    known = {m for (m,) in db.session.query(ReceiptOrder.message_id).filter(
        ReceiptOrder.message_id.like(f'{source}:%'))}
    oldest = date.today() - timedelta(days=3 * 366)
    new = old = 0

    def signature(when, total, items):
        return (when, total, tuple(sorted((i['name'], i['price']) for i in items)))

    # Wegmans sometimes lists the same receipt twice under two ids: an exact copy
    # (same day, total and items) is skipped. Short receipts can really repeat
    # (two coffees in a day), so only ones with 3 or more items count.
    copies = set()
    for o in ReceiptOrder.query.filter(ReceiptOrder.store == source, ReceiptOrder.order_date >= oldest):
        rows_ = [{'name': i.name, 'price': i.price} for i in o.items]
        if len(rows_) >= 3:
            copies.add(signature(o.order_date, o.total, rows_))
    for r in rows:
        if not isinstance(r, dict):
            raise ReceiptError('A receipt in the file is not readable.')
        try:
            when = date.fromisoformat(str(r.get('date'))[:10])
        except ValueError:
            raise ReceiptError(f'A receipt has no readable date ({str(r.get("date"))[:20]}).') from None
        total = _money(r.get('total'), 'A receipt total')
        ref = str(r.get('id') or f'{when.isoformat()}-{total}')[:120]
        key = f'{source}:{ref}'
        if key in known:
            old += 1
            continue
        if when < oldest or when > date.today() + timedelta(days=1) or total <= 0:
            continue
        items = []
        for it in (r.get('items') or [])[:300]:
            if not isinstance(it, dict) or not str(it.get('name') or '').strip():
                continue
            price = _money(it.get('price'), 'An item price')
            qty = it.get('quantity')
            qty = int(qty) if isinstance(qty, (int, float)) and not isinstance(qty, bool) and 0 < qty < 1000 else 1
            dept = ' '.join(str(it.get('department') or '').split())[:80] or None
            if price < 0 and items:
                # A coupon or club discount: take it off the item before it
                if items[-1]['price'] + price >= 0:
                    items[-1]['price'] += price
                continue
            if price <= 0:
                continue
            items.append({'name': ' '.join(str(it['name']).split())[:300], 'price': price,
                          'quantity': qty, 'department': dept})
        sig = signature(when, total, items)
        if len(items) >= 3 and sig in copies:
            old += 1
            continue
        copies.add(sig)
        tax = r.get('tax')
        order = ReceiptOrder(message_id=key, store=source, order_ref=str(r.get('number') or '')[:80] or None,
                             order_date=when, total=total,
                             tax=_money(tax, 'Tax') if isinstance(tax, (int, float)) and not isinstance(tax, bool) else None,
                             subject=(str(r.get('store') or '') and f'{STORES[source][0]} {r.get("store")}'[:300]) or None)
        for it in items:
            order.items.append(ReceiptItem(**it))
        db.session.add(order)
        known.add(key)
        new += 1
    db.session.commit()
    return new, old


def wegmans_bookmarklet():
    """The bookmark that saves Wegmans receipts to a file, as a javascript: link
    (from app/bookmarklets/wegmans.js, with comments and indentation removed)."""
    import os
    from urllib.parse import quote
    path = os.path.join(os.path.dirname(__file__), 'bookmarklets', 'wegmans.js')
    if not os.path.exists(path):
        return None
    lines = []
    for line in open(path, encoding='utf-8'):
        line = line.strip()
        if line and not line.startswith('//'):
            lines.append(line)
    return 'javascript:' + quote(chr(10).join(lines), safe="(){}[];,.:=+-*/!?&|<>'\"@$_ ")


# --- matching to transactions --------------------------------------------------

def candidates(order, window_before=2, window_after=None):
    """Charges that could be this order: same store, nearby date, not already
    claimed by another order."""
    if window_after is None:
        window_after = 7 if order.store in IMPORT_SOURCES or order.store == 'photo' else 21
    pattern = _store_pattern(order)
    taken = {t for (t,) in db.session.query(ReceiptOrder.transaction_id)
             .filter(ReceiptOrder.transaction_id.isnot(None), ReceiptOrder.id != order.id)}
    q = (Transaction.query.filter(Transaction.amount < 0, Transaction.is_parent.is_(False),
                                  Transaction.parent_id.is_(None),
                                  Transaction.date >= order.order_date - timedelta(days=window_before),
                                  Transaction.date <= order.order_date + timedelta(days=window_after))
         .order_by(Transaction.date))
    # A photographed receipt's store may show up under another name on the card
    # (a parent company, a payment processor), so its exact total also counts
    return [t for t in q if t.id not in taken
            and (pattern is None and order.store != 'photo'
                 or (pattern is not None and pattern.search(' '.join(filter(None, [t.payee_name, t.imported_payee]))))
                 or (order.store == 'photo' and -t.amount == order.total))]


_NOT_NAME = {'the', 'and', 'store', 'stores', 'inc', 'llc', 'market', 'shop', 'company', 'co'}


def _store_pattern(order):
    pattern = STORES.get(order.store, (None, None, None))[2]
    if pattern:
        return re.compile(pattern, re.I)
    words = [w for w in re.findall(r"[a-z][a-z']{2,}", (order.subject or '').lower()) if w not in _NOT_NAME]
    return re.compile('|'.join(re.escape(w) for w in words[:2]), re.I) if words else None


def match_all():
    """Link unmatched orders to the charge with exactly the order total."""
    n = 0
    for order in ReceiptOrder.query.filter(ReceiptOrder.transaction_id.is_(None),
                                           ReceiptOrder.status == 'new'):
        exact = [t for t in candidates(order) if -t.amount == order.total]
        if exact:
            exact.sort(key=lambda t: abs((t.date - order.order_date).days))
            order.transaction_id, order.match_kind = exact[0].id, 'auto'
            suggest(order)
            n += 1
    db.session.commit()
    return n


# --- category suggestions -------------------------------------------------------

CONCEPTS = {
    # Checked in this order: alcohol before groceries, so "beer" isn't food
    'alcohol': (r'(?<!root )\bbeer\b|\bwine\b|liquor|spirits|hard (seltzer|cider|lemonade)|\blager\b|\bipa\b|(?<!ginger )\bale\b|'
                r'\bstout\b|vodka|whiske?y|bourbon|\btequila\b|\brum\b|\bgin\b|prosecco|champagne',
                ('alcohol', 'liquor', 'beer', 'wine', 'booze')),
    'groceries': (r'food|snack|coffee|tea\b|cereal|grocery|organic|chocolate|candy|nuts|pasta|sauce|drink|water|soda',
                  ('grocer', 'food')),
    'household': (r'paper towel|toilet paper|tissue|detergent|trash bag|garbage bag|cleaner|cleaning|dish|sponge|'
                  r'laundry|bleach|wipes(?! baby)|ziploc|foil|light bulb|batteries', ('household', 'supplies', 'home')),
    'kids': (r'diaper|baby|toddler|kids?\b|infant|toy|lego|crayon|stroller|pacifier|crib', ('kid', 'child', 'baby')),
    'pets': (r'\bdog\b|\bcat\b|pet\b|puppy|kitten|litter|kibble|chew|leash|collar', ('pet', 'dog', 'cat')),
    'health': (r'vitamin|supplement|medicine|tylenol|advil|ibuprofen|allergy|bandage|first aid|thermometer|'
               r'prescription|probiotic|\btablets?\b|capsules?|caplets?|softgels?|antacid|cold (&|and) flu|cough|'
               r'acetaminophen|naproxen|aspirin|loratadine|cetirizine|fexofenadine|melatonin|nasal|eye drops|'
               r'pain relie|topcare|equate|health tablets', ('health', 'medical', 'pharmacy')),
    'personal': (r'shampoo|conditioner|toothpaste|toothbrush|razor|deodorant|lotion|soap|makeup|cosmetic|'
                 r'skin care|hair|floss|soft-?picks|denture|mouthwash|dental|tampon|\bpads\b|sunscreen|lip balm|'
                 r'body wash|cotton swab|q-?tips', ('personal', 'toiletr', 'beauty', 'care')),
    'clothing': (r'shirt|t-shirt|pants|jeans|shoe|sneaker|sock|jacket|coat|dress|sweater|hoodie|underwear|'
                 r'legging|boot', ('cloth', 'apparel')),
    'electronics': (r'cable|charger|usb|hdmi|headphone|earbud|phone case|keyboard|mouse|monitor|ssd|'
                    r'memory card|router|speaker|adapter', ('electronic', 'tech', 'gadget', 'computer')),
    'home_improvement': (r'screw|drill|tool|paint|hardware|lumber|faucet|filter|caulk|tape measure|outlet',
                         ('improvement', 'maintenance', 'repair', 'home')),
    'books': (r'paperback|hardcover|kindle|book\b|novel|audible', ('book', 'media', 'entertainment')),
    'office': (r'printer|ink|toner|notebook|pens?\b|stapler|envelope|office|binder', ('office', 'school')),
}
_WORD = re.compile(r'[a-z]{3,}')
_STOP = {'the', 'and', 'for', 'with', 'pack', 'count', 'size', 'set', 'new', 'inch', 'black', 'white',
         'amazon', 'basics', 'pcs', 'piece', 'pieces', 'ounce', 'fl', 'oz', 'from', 'your', 'item',
         'wegmans', 'family', 'organic', 'large', 'small', 'medium', 'original', 'classic'}


def _words(name):
    return {w for w in _WORD.findall(name.lower()) if w not in _STOP}


def _concept_categories():
    """Map each concept to one of your Actual categories by name, if any fits."""
    cats = [c for c in Category.query.filter_by(is_income=False, hidden=False)]
    out = {}
    for concept, (_, names) in CONCEPTS.items():
        # A category's own name first ("Baby supplies"), then its group ("Kids: Activities")
        for label in (lambda c: c.name.lower(), lambda c: (c.group.name if c.group else '').lower()):
            # At the start of a word: "cat" shouldn't find "Vacation"
            hit = next((c for n in names for c in cats if re.search(r'\b' + n, label(c))), None)
            if hit:
                out[concept] = hit.id
                break
    return out


def _norm(text):
    """'Produce & Floral' -> ['produce', 'and', 'floral']; plural s dropped."""
    words = re.findall(r'[a-z0-9]+', (text or '').lower().replace('&', ' and '))
    return [w[:-1] if len(w) > 3 and w.endswith('s') and not w.endswith('ss') else w for w in words]


def _is_catchall(department):
    return ' '.join((department or '').lower().split()) in CATCHALL_DEPARTMENTS


def _dept_norm(department):
    return ' '.join(_norm(department))


# Built-in department rules: department -> the category name to use instead
# ('other' = your Other/Misc category). The department table on the Wegmans
# page overrides these.
DEPARTMENT_RULES = {_dept_norm(k): v for k, v in {
    'Deli': 'Meat',
    'Health & Beauty': 'other', 'Health and Wellness': 'other', 'Health': 'other', 'Wellness': 'other',
    'Beauty': 'other', 'Personal Care': 'other', 'Pharmacy': 'other', 'Medicine': 'other',
    'Vitamins & Supplements': 'other', 'Vitamins': 'other',
}.items()}


def department_map():
    """Your own department -> category choices (Wegmans page), {normalized: id}."""
    import json
    try:
        data = json.loads(get_setting('wegmans_departments') or '{}')
    except ValueError:
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(data, dict) else {}


def set_department_map(mapping):
    import json
    set_setting('wegmans_departments', json.dumps({_dept_norm(k): v for k, v in mapping.items() if v}))


def _department_categories(cats):
    """A function from a store department to one of your categories by name:
    'Dairy' -> 'Groceries: Dairy', 'Produce & Floral' -> 'Groceries: Produce',
    and a catch-all ('More Departments') -> a category named Other/Misc. When
    names repeat across groups, a group that looks like food shopping wins."""
    def rank(c):
        group = (c.group.name if c.group else '').lower()
        return 0 if re.search(r'grocer|food|wegmans|supermarket', group) else 1
    cats = sorted(cats, key=rank)
    named = [(c, _norm(re.sub(r'\(.*?\)', '', c.name))) for c in cats]
    other = next((c for c, n in named if n and n[0] in ('other', 'misc', 'miscellaneou', 'more')), None)

    def find(department):
        if _is_catchall(department):
            return other.id if other else None
        rule = DEPARTMENT_RULES.get(_dept_norm(department))
        if rule == 'other':
            return other.id if other else None
        if rule and find(rule):
            return find(rule)
        dept = _norm(department)
        if not dept:
            return None
        for c, n in named:  # the whole name: "Prepared Foods"
            if n == dept:
                return c.id
        for c, n in named:  # the first word: "Produce & Floral" -> "Produce"
            if n and n[0] == dept[0] and n[0] not in ('and', 'the'):
                return c.id
        return None
    return find


def suggest(order, only_empty=False):
    """Fill in each item's category (with `only_empty`, just the ones without
    one). With a store department (Wegmans): what you chose for that department
    before, else your category with the department's name. Otherwise, or when
    that finds nothing: what you chose before for similar words, then keyword
    hints matched to your category names, else the charge's current category."""
    if only_empty and all(i.category_id for i in order.items):
        return
    keep = {i.id: (i.category_id, i.source, i.reason) for i in order.items if only_empty and i.category_id}
    txn = db.session.get(Transaction, order.transaction_id) if order.transaction_id else None
    fallback = txn.category_id if txn else None
    hints = defaultdict(lambda: defaultdict(int))
    for h in CategoryHint.query.all():
        hints[h.word][h.category_id] += h.count
    concepts = _concept_categories()
    cats = Category.query.filter_by(is_income=False, hidden=False).all()
    by_department = _department_categories(cats)
    valid = {c.id for c in cats}
    yours = {k: v for k, v in department_map().items() if v in valid}
    for item in order.items:
        category_id, source = _pick(item, yours, by_department, hints, concepts, fallback)
        # Claude's pick stands unless you've taught the app something about the item
        if item.source == 'claude' and item.category_id in valid and source in ('charge', 'catchall', 'keyword'):
            continue
        item.category_id, item.source, item.reason = category_id, source, None
    for item in order.items:
        if item.id in keep:
            item.category_id, item.source, item.reason = keep[item.id]


def _pick(item, yours, by_department, hints, concepts, fallback):
    """(category id, how it was picked) for one item."""
    # Your choice in the department table on the Wegmans page comes first
    if item.department and yours.get(_dept_norm(item.department)):
        return yours[_dept_norm(item.department)], 'table'
    # Then a built-in rule (Deli -> Meat, Pharmacy -> Other...)
    if item.department and DEPARTMENT_RULES.get(_dept_norm(item.department)) and by_department(item.department):
        return by_department(item.department), 'rule'
    real_dept = bool(item.department) and not _is_catchall(item.department)
    # A real department decides on its own: your category with the department's
    # name, else what you chose for that department before. (Words like
    # "Wegmans" in every item name would otherwise drag everything together.)
    if real_dept:
        learned = hints.get(_dept_key(item.department), {})
        chosen = by_department(item.department) or (max(learned, key=learned.get) if learned else None)
        if chosen:
            return chosen, 'dept'
    # No department, or a catch-all one: this exact item as you approved it before
    exact = hints.get(_item_key(item.name), {})
    if exact:
        return max(exact, key=exact.get), 'words'
    # Medicine and hygiene in a store's catch-all go to your Other category
    if (item.department and by_department(item.department)
            and re.search(CONCEPTS['health'][0] + '|' + CONCEPTS['personal'][0], item.name, re.I)):
        return by_department(item.department), 'rule'
    # Shared words only for items with no department at all (order emails): in a
    # catch-all they mislead ("Thin Sliced Chicken" -> "Ultra Thin Pads" as meat)
    if not item.department:
        votes = defaultdict(int)
        for w in _words(item.name):
            for cat, n in hints.get(w, {}).items():
                votes[cat] += n
        if votes:
            return max(votes, key=votes.get), 'words'
    if item.department and by_department(item.department):
        return by_department(item.department), 'catchall'  # catch-all -> your "Other" category
    described = f'{item.department or ""} {item.name}'
    for concept, (pattern, _) in CONCEPTS.items():
        if concept in concepts and re.search(pattern, described, re.I):
            return concepts[concept], 'keyword'
    return fallback, 'charge'


def department_rows(extra=('Deli', 'Health & Beauty', 'Pharmacy')):
    """For the department table: each Wegmans department seen (plus a few
    common ones) with your choice and what it gets automatically."""
    cats = Category.query.filter_by(is_income=False, hidden=False).all()
    by_department = _department_categories(cats)
    yours = department_map()
    hints = defaultdict(lambda: defaultdict(int))
    for h in CategoryHint.query.filter(CategoryHint.word.like('dept:%')):
        hints[h.word][h.category_id] += h.count
    seen = {d for (d,) in db.session.query(ReceiptItem.department).join(ReceiptOrder)
            .filter(ReceiptOrder.store == 'wegmans', ReceiptItem.department.isnot(None)).distinct()}
    names = {}
    for d in sorted(seen) + list(extra):
        names.setdefault(_dept_norm(d), d)
    rows = []
    for key, name in sorted(names.items(), key=lambda kv: kv[1].lower()):
        learned = hints.get(_dept_key(name), {})
        if DEPARTMENT_RULES.get(key) and by_department(name):
            auto, how = by_department(name), 'built-in rule'
        elif by_department(name):
            auto, how = by_department(name), 'catch-all' if _is_catchall(name) else 'same name'
        elif learned and not _is_catchall(name):
            auto, how = max(learned, key=learned.get), 'learned from your approvals'
        else:
            auto, how = None, ''
        rows.append({'name': name, 'chosen': yours.get(key), 'auto': auto, 'how': how})
    return rows


# --- Claude for items the app doesn't recognize ----------------------------------

# Picked without knowing the item: just the charge's category, or a store's
# catch-all department ("More Departments" -> your Other category)
UNRECOGNIZED = ('charge', 'catchall', None)
CLAUDE_MAX_ITEMS = 300
CLAUDE_BATCH = 100

ITEM_SCHEMA = {
    'type': 'object',
    'properties': {
        'items': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'i': {'type': 'integer', 'description': 'Item number from the list'},
                    'c': {'type': 'integer', 'description': 'Category number, or 0 if no category fits'},
                    'reason': {'type': 'string', 'description': 'A few words'},
                },
                'required': ['i', 'c', 'reason'],
                'additionalProperties': False,
            },
        },
    },
    'required': ['items'],
    'additionalProperties': False,
}

ITEM_SYSTEM = """You sort the items on a household's store receipts into the household's own
budget categories, so a single grocery or Amazon charge can be split (food vs.
beer, pet food, household supplies, medicine...). Item names are shortened by
the store: decode abbreviations and brand names. Prefer the most specific
category that fits, and the household's past choices for similar items. Only
choose from the numbered categories given; use 0 when nothing fits or you
can't tell what the item is."""


def unrecognized_items():
    """Items on matched receipts waiting on Review whose category was only a
    guess and that Claude hasn't been asked about yet."""
    q = (ReceiptItem.query.join(ReceiptOrder)
         .filter(ReceiptOrder.status == 'new', ReceiptOrder.transaction_id.isnot(None),
                 ReceiptItem.included.is_(True)))
    return [i for i in q if i.source in UNRECOGNIZED]


def _past_items(cat_names, limit=80):
    """'BLUE DIAMOND ALMONDS -> Food: Groceries' from receipts approved before."""
    seen, out = set(), []
    q = (ReceiptItem.query.join(ReceiptOrder).filter(ReceiptOrder.status == 'applied',
                                                     ReceiptItem.category_id.isnot(None))
         .order_by(ReceiptOrder.order_date.desc()).limit(1000))
    for i in q:
        key = ' '.join(i.name.lower().split())[:60]
        if key in seen or i.category_id not in cat_names:
            continue
        seen.add(key)
        out.append(f'{i.name[:80]} -> {cat_names[i.category_id]}')
        if len(out) >= limit:
            break
    return out


def ask_claude(user=None):
    """Ask Claude about unrecognized items (once per distinct item). Returns
    the number of items it gave a category. Only store, department and item
    names are sent; nothing about accounts or cards."""
    from . import ai
    from .categorize import _categories
    if not ai.available('categorize'):
        return 0
    items = unrecognized_items()
    if not items:
        return 0
    cats = _categories()
    if not cats:
        return 0
    cat_names = dict(cats)
    stores = {k: v[0] for k, v in STORES.items()}
    groups = {}
    for it in items:
        key = (it.order.store, (it.department or '').lower(), ' '.join(it.name.lower().split()))
        groups.setdefault(key, []).append(it)
    keys = list(groups)[:CLAUDE_MAX_ITEMS]
    nl = chr(10)
    cat_lines = nl.join(f'{n}. {name}' for n, (_, name) in enumerate(cats, start=1))
    examples = nl.join(_past_items(cat_names)) or '(none yet)'
    made = 0
    for start in range(0, len(keys), CLAUDE_BATCH):
        batch = keys[start:start + CLAUDE_BATCH]
        lines = nl.join(
            f'{n}. {stores.get(k[0], k[0])} | {groups[k][0].department or ""} | {groups[k][0].name[:120]}'
            for n, k in enumerate(batch, start=1))
        prompt = (f'Categories:{nl}{cat_lines}{nl}{nl}Items sorted before (item -> category):{nl}{examples}{nl}{nl}'
                  f'Items (number | store | store department | item):{nl}{lines}{nl}{nl}'
                  'Give a category number for every item.')
        data = ai.call('categorize', ITEM_SYSTEM, prompt, user=user, effort='low', schema=ITEM_SCHEMA)
        for a in data.get('items', []):
            n, c = a.get('i'), a.get('c')
            if not isinstance(n, int) or not 1 <= n <= len(batch):
                continue
            cat_id = cats[c - 1][0] if isinstance(c, int) and 1 <= c <= len(cats) else None
            for it in groups[batch[n - 1]]:
                if cat_id:
                    it.category_id, it.source = cat_id, 'claude'
                    it.reason = (a.get('reason') or '')[:200] or None
                    made += 1
        for k in batch:  # asked once: keep the guess when Claude couldn't tell
            for it in groups[k]:
                if it.source != 'claude':
                    it.source = 'asked'
        db.session.commit()
    return made


def finish_import(user_id, write=True):
    """After an upload: Claude for unrecognized items, then auto-approve
    exact matches and write them to Actual. Returns the number approved."""
    from . import ai
    from .models import User
    user = db.session.get(User, user_id) if user_id else None
    try:
        ask_claude(user)
    except ai.AIError as e:
        db.session.rollback()
        current_app.logger.warning('Claude could not sort receipt items: %s', e)
    n = auto_approve(user) if (auto_approve_on() and user is not None) else 0
    db.session.commit()
    if n and write:
        apply_queued()
    return n


def finish_import_in_background(user_id):
    """finish_import without holding up the upload page (when testing it
    runs right away, without writing to Actual). Returns None: the number
    approved isn't known yet."""
    app = current_app._get_current_object()
    if app.testing:
        finish_import(user_id, write=False)
        return None

    def work():
        with app.app_context():
            try:
                finish_import(user_id)
            except Exception:  # noqa: BLE001
                app.logger.exception('Finishing the receipt import failed')

    threading.Thread(target=work, daemon=True).start()
    return None


# --- photos of paper receipts -------------------------------------------------------

PHOTO_MAX_FILES = 4
PHOTO_MAX_BYTES = 5 * 1024 * 1024  # Claude's limit per image
PHOTO_TYPES = {'image/jpeg', 'image/png', 'image/webp', 'image/gif'}

PHOTO_SCHEMA = {
    'type': 'object',
    'properties': {
        'readable': {'type': 'boolean', 'description': 'False if this is not a receipt or too unclear to read'},
        'store': {'type': 'string', 'description': "Store name as printed, e.g. \"Target\" or \"Joe's Hardware\""},
        'date': {'type': 'string', 'description': 'Purchase date, YYYY-MM-DD, or empty if not printed'},
        'total': {'type': 'number', 'description': 'Amount paid in dollars (the grand total after tax)'},
        'tax': {'type': 'number', 'description': 'Sales tax in dollars, 0 if none shown'},
        'items': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'name': {'type': 'string', 'description': 'Item as printed, abbreviations expanded where clear'},
                    'price': {'type': 'number',
                              'description': 'Dollars for the whole line; a discount or coupon line is negative'},
                    'quantity': {'type': 'integer'},
                    'c': {'type': 'integer', 'description': 'Category number, or 0 if none fits'},
                },
                'required': ['name', 'price', 'quantity', 'c'],
                'additionalProperties': False,
            },
        },
        'note': {'type': 'string', 'description': 'Anything unclear, in a few words, or empty'},
    },
    'required': ['readable', 'store', 'date', 'total', 'tax', 'items', 'note'],
    'additionalProperties': False,
}

PHOTO_SYSTEM = """You read photos of a household's paper store receipts. Several photos are
parts of the same long receipt, in order. Copy what is printed: store name,
purchase date, every purchased item with its line price, discounts and coupons
as negative lines right after the item they apply to, sales tax, and the total
paid. Don't list subtotals, tax, payment, change or loyalty-points lines as
items. Then give each item the best of the household's numbered budget
categories (the most specific that fits; 0 if none fits). If the photos aren't
a receipt or can't be read, set readable to false."""


def read_photo(images, user=None, today=None):
    """images: [(bytes, mime type)] of one receipt. Claude reads it; the
    receipt is saved as an order (items categorized) and matched to its card
    charge. Returns (order, matched). The photos themselves aren't kept."""
    import base64
    import hashlib
    from . import ai
    from .categorize import _categories
    today = today or date.today()
    if not images:
        raise ReceiptError('Choose a photo of the receipt first.')
    for data, mime in images:
        if mime not in PHOTO_TYPES:
            raise ReceiptError('Use a JPEG or PNG photo. (On an iPhone, choose the photo from the library or '
                               'take it from this page; the page converts it.)')
        if len(data) > PHOTO_MAX_BYTES:
            raise ReceiptError('That photo is over 5 MB. Take it from this page (it shrinks photos before '
                               'uploading) or use a smaller one.')
    key = 'photo:' + hashlib.sha256(b''.join(d for d, _ in images)).hexdigest()[:40]
    if ReceiptOrder.query.filter_by(message_id=key).first():
        raise ReceiptError('That photo was read already; the receipt is on Review (or was handled).')
    cats = _categories()
    nl = chr(10)
    cat_lines = nl.join(f'{n}. {name}' for n, (_, name) in enumerate(cats, start=1)) or '(none yet: answer 0)'
    content = [{'type': 'image', 'source': {'type': 'base64', 'media_type': mime,
                                            'data': base64.b64encode(data).decode()}} for data, mime in images]
    content.append({'type': 'text', 'text': f'Categories:{nl}{cat_lines}{nl}{nl}Today is {today.isoformat()}. '
                                            'Read this receipt.'})
    r = ai.call('categorize', PHOTO_SYSTEM, content, user=user, effort='medium', schema=PHOTO_SCHEMA)
    if not r.get('readable'):
        raise ReceiptError("Claude couldn't read a receipt in that photo"
                           + (f" ({str(r.get('note'))[:120]})" if r.get('note') else '')
                           + '. Try again in good light, flat, with the whole receipt in view.')
    try:
        when = date.fromisoformat(str(r.get('date') or '')[:10])
    except ValueError:
        when = today
    if when > today + timedelta(days=1) or when < today - timedelta(days=3 * 366):
        when = today
    total = _money(r.get('total'), 'The receipt total')
    if total <= 0:
        raise ReceiptError("Claude couldn't find the receipt's total. Make sure it's in the photo.")
    items = []
    for it in (r.get('items') or [])[:300]:
        name = ' '.join(str(it.get('name') or '').split())[:300]
        price = _money(it.get('price'), 'An item price')
        if not name:
            continue
        if price < 0 and items:
            if items[-1]['price'] + price >= 0:
                items[-1]['price'] += price
            continue
        if price <= 0:
            continue
        qty = it.get('quantity')
        qty = qty if isinstance(qty, int) and not isinstance(qty, bool) and 0 < qty < 1000 else 1
        c = it.get('c')
        cat_id = cats[c - 1][0] if isinstance(c, int) and 1 <= c <= len(cats) else None
        items.append({'name': name, 'price': price, 'quantity': qty, 'category_id': cat_id,
                      'source': 'claude' if cat_id else 'asked'})
    if not items:
        raise ReceiptError("Claude couldn't read any items on that receipt.")
    tax = r.get('tax')
    store = ' '.join(str(r.get('store') or '').split())[:120] or 'Store receipt'
    order = ReceiptOrder(message_id=key, store='photo', order_date=when, total=total, subject=store,
                         tax=_money(tax, 'Tax') if isinstance(tax, (int, float)) and not isinstance(tax, bool) and tax > 0
                         else None)
    for it in items:
        order.items.append(ReceiptItem(**it))
    db.session.add(order)
    db.session.flush()
    exact = [t for t in candidates(order) if -t.amount == order.total]
    if exact:
        exact.sort(key=lambda t: abs((t.date - order.order_date).days))
        order.transaction_id, order.match_kind = exact[0].id, 'auto'
        suggest(order)
    db.session.commit()
    return order, bool(exact)


def auto_approve_on():
    return get_setting('wegmans_auto_approve', '1') == '1'


def approve_and_write():
    """Claude for unrecognized items, approve exact matches, write them to
    Actual. Runs after each sync, because a card charge usually appears a day
    or two after the receipt. Returns the number approved. Anything left queued
    (the writer was busy) goes out next time."""
    try:
        ask_claude()
    except Exception:  # noqa: BLE001 - recorded in Settings -> Claude usage
        db.session.rollback()
        current_app.logger.warning('Claude could not sort receipt items', exc_info=True)
    n = auto_approve(None) if auto_approve_on() else 0
    n += auto_approve_emails(None) if email_auto_approve_on() else 0
    db.session.commit()
    if ReceiptOrder.query.filter_by(status='queued').first() and not current_app.testing:
        apply_queued()
    return n


# --- emailed orders (Amazon, Home Depot...) ----------------------------------------

STALE_DAYS = 60
SURE_SOURCES = ('table', 'rule', 'dept', 'words', 'keyword', 'claude')  # not just the charge's category


def email_auto_approve_on():
    return get_setting('email_auto_approve', '0') == '1'


def email_order_ready(o, valid):
    """An emailed order that needs no decision: the charge is exactly the order
    total, the items (plus tax and shipping) add up to that total, so nothing
    was missed reading the email, and every item has a real category."""
    txn = db.session.get(Transaction, o.transaction_id) if o.transaction_id else None
    items = [i for i in o.items if i.included]
    if txn is None or o.match_kind != 'auto' or -txn.amount != o.total or not items:
        return False
    if abs(sum(i.price for i in items) + (o.tax or 0) + (o.shipping or 0) - o.total) > 2:
        return False
    return all(i.category_id in valid and i.source in SURE_SOURCES for i in items)


def auto_approve_emails(user):
    """Approve emailed orders that pass email_order_ready. Returns the number."""
    valid = {c.id for c in Category.query.filter_by(hidden=False)}
    n = 0
    for o in ReceiptOrder.query.filter(ReceiptOrder.status == 'new', ReceiptOrder.store.notin_(
            list(IMPORT_SOURCES) + ['photo'])):
        if email_order_ready(o, valid):
            o.status, o.result = 'queued', 'Approved automatically (exact match); waiting to be written to Actual…'
            o.decided_by_id, o.decided_at = user.id if user is not None else None, utcnow()
            n += 1
    return n


def stale_orders(today=None):
    """Orders still without a charge STALE_DAYS after the order: it won't come."""
    cutoff = (today or date.today()) - timedelta(days=STALE_DAYS)
    return (ReceiptOrder.query.filter(ReceiptOrder.status == 'new', ReceiptOrder.transaction_id.is_(None),
                                      ReceiptOrder.order_date < cutoff).all())


def auto_approve(user, store='wegmans'):
    """Approve waiting receipts that need no decision: matched to a charge of
    exactly the receipt total, and every item has one of your categories.
    Returns the number approved (the caller writes them to Actual)."""
    valid = {c.id for c in Category.query.filter_by(hidden=False)}
    n = 0
    for o in ReceiptOrder.query.filter_by(store=store, status='new', match_kind='auto'):
        txn = db.session.get(Transaction, o.transaction_id) if o.transaction_id else None
        items = [i for i in o.items if i.included]
        if txn is None or -txn.amount != o.total or not items or any(i.category_id not in valid for i in items):
            continue
        o.status, o.result = 'queued', 'Approved automatically (exact match); waiting to be written to Actual…'
        o.decided_by_id, o.decided_at = user.id if user is not None else None, utcnow()
        n += 1
    return n


def resuggest_waiting(store='wegmans'):
    """After the department table changes: receipts waiting on Review get
    fresh suggestions (choices there are only saved on approve)."""
    n = 0
    for o in ReceiptOrder.query.filter_by(store=store, status='new'):
        suggest(o)
        n += 1
    return n


def _item_key(name):
    """CategoryHint key for one exact item ("Always Ultra Thin Pads")."""
    import hashlib
    return 'item:' + hashlib.sha1(' '.join(name.lower().split()).encode()).hexdigest()[:24]


def _dept_key(department):
    return 'dept:' + ' '.join(department.lower().split())[:55]


def learn(order):
    for item in order.items:
        if not item.included or not item.category_id:
            continue
        # A catch-all "department" says nothing about the item: learn its words only
        dept = {_dept_key(item.department)} if item.department and not _is_catchall(item.department) else set()
        for w in _words(item.name) | dept | {_item_key(item.name)}:
            hint = CategoryHint.query.filter_by(word=w, category_id=item.category_id).first()
            if hint:
                hint.count += 1
            else:
                db.session.add(CategoryHint(word=w[:60], category_id=item.category_id))


# --- turning an approved order into a change for Actual ----------------------

def plan_change(order):
    """The change to send to Actual: one category, or a split by category.
    Item prices are scaled so the parts add up to the charge exactly (tax and
    shipping are shared out in proportion)."""
    txn = db.session.get(Transaction, order.transaction_id)
    if txn is None:
        raise ReceiptError('The matched transaction is no longer in the synced data.')
    items = [i for i in order.items if i.included]
    if not items:
        raise ReceiptError('No items are marked as part of this charge.')
    by_cat = defaultdict(int)
    names = defaultdict(list)
    for i in items:
        by_cat[i.category_id] += i.price
        names[i.category_id].append(i.name)
    base = {'id': txn.id, 'account': txn.account_id, 'date': txn.date.isoformat(),
            'expectAmount': txn.amount, 'expectCategory': txn.category_id}
    if len(by_cat) == 1:
        (cat,) = by_cat
        if cat == txn.category_id:
            return None  # already right
        return dict(base, category=cat)
    total_items = sum(by_cat.values())
    cats = sorted(by_cat, key=lambda c: -by_cat[c])
    exact = [txn.amount * by_cat[c] / total_items for c in cats]
    parts = [int(x) for x in exact]  # amounts are negative; int() rounds toward zero
    remainder = txn.amount - sum(parts)
    order_by_frac = sorted(range(len(cats)), key=lambda k: -(abs(exact[k]) - abs(parts[k])))
    step = -1 if remainder < 0 else 1
    for k in order_by_frac[:abs(remainder)]:
        parts[k] += step
    subs = [{'amount': parts[k], 'category': cats[k],
             'notes': '; '.join(names[cats[k]])[:200]} for k in range(len(cats))]
    return dict(base, subtransactions=subs)


_apply_lock = threading.Lock()


def apply_queued():
    """Write every approved order and category suggestion to Actual in one go,
    then re-sync."""
    from .actual_sync import SyncError, actual_settings, run_helper, run_sync
    if not _apply_lock.acquire(blocking=False):
        return
    try:
        orders = ReceiptOrder.query.filter_by(status='queued').all()
        changes, by_txn = [], {}
        for o in orders:
            try:
                change = plan_change(o)
            except ReceiptError as e:
                o.status, o.result = 'failed', str(e)
                continue
            if change is None:
                o.status, o.result = 'applied', 'Already in the right category; nothing to change.'
                learn(o)
                continue
            changes.append(change)
            by_txn[change['id']] = o
        from .categorize import plan_change as plan_category
        from .models import CategorySuggestion
        for sug in CategorySuggestion.query.filter_by(status='queued').all():
            change = plan_category(sug)
            if change is None:
                sug.status, sug.result = 'failed', 'The transaction is no longer in the synced data.'
            elif change['id'] in by_txn:
                sug.status, sug.result = 'failed', 'A receipt for this charge is being written instead.'
            elif change['expectCategory'] == change['category']:
                sug.status, sug.result = 'applied', 'Already in that category.'
            else:
                changes.append(change)
                by_txn[change['id']] = sug
        db.session.commit()
        if not changes:
            return
        try:
            out = run_helper(actual_settings(), script='apply.mjs', extra={'changes': changes})
        except SyncError as e:
            for o in by_txn.values():
                o.status, o.result = 'failed', str(e)
            db.session.commit()
            return
        for r in out.get('results', []):
            o = by_txn.get(r['id'])
            if o is None:
                continue
            o.status = 'applied' if r['ok'] else 'failed'
            o.result = 'Written to Actual.' if r['ok'] else f'Not changed: {r["message"]}.'
            if r['ok'] and isinstance(o, ReceiptOrder):
                learn(o)
        from .security import audit
        audit('actual_write', f'{sum(1 for r in out.get("results", []) if r["ok"])} of {len(changes)} applied',
              user=None)
        db.session.commit()
        try:
            run_sync('manual')  # bring the new categories back into this app
        except SyncError:
            pass
    finally:
        _apply_lock.release()


def apply_in_background():
    app = current_app._get_current_object()
    if app.testing:
        return

    def work():
        with app.app_context():
            try:
                apply_queued()
            except Exception:  # noqa: BLE001
                app.logger.exception('Writing approved categories failed')

    threading.Thread(target=work, daemon=True).start()
