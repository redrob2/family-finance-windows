"""Database tables.

Money is stored the way Actual stores it: whole cents as integers
(-1234 = -$12.34), so sums never pick up floating-point drift.
"""
from datetime import datetime, timezone

from flask_login import UserMixin

from .extensions import db


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False)
    display_name = db.Column(db.String(80), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    # Encrypted TOTP secret; totp_enabled only once a code from it was confirmed
    totp_secret = db.Column(db.Text)
    totp_enabled = db.Column(db.Boolean, default=False, nullable=False)
    # Last accepted 30-second step, so the same code can't be used twice
    totp_last_step = db.Column(db.Integer, default=0, nullable=False)
    # Set when an admin creates the account or resets the password
    must_change_password = db.Column(db.Boolean, default=False, nullable=False)
    failed_logins = db.Column(db.Integer, default=0, nullable=False)
    locked_until = db.Column(db.DateTime)
    # Bumped on password change / sign-out everywhere; old sessions stop working
    session_version = db.Column(db.Integer, default=1, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    last_login_at = db.Column(db.DateTime)
    # Random id that passkeys carry for this account (base64url), made when the first is added
    webauthn_id = db.Column(db.String(64))

    recovery_codes = db.relationship('RecoveryCode', backref='user', cascade='all, delete-orphan')
    passkeys = db.relationship('Passkey', backref='user', cascade='all, delete-orphan',
                               order_by='Passkey.id')

    def get_id(self):
        # Includes the session version so a password change signs out other devices
        return f'{self.id}:{self.session_version}'

    @property
    def is_active(self):
        return self.active


class TrustedDevice(db.Model):
    """A browser where the authenticator code was entered with "remember this
    device": for 30 days it only needs the password. The cookie holds a random
    token; only its hash is kept here. Changing the password or signing out
    other devices (session_version) ends every one."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True, nullable=False)
    token_hash = db.Column(db.String(64), nullable=False)
    session_version = db.Column(db.Integer, nullable=False)
    label = db.Column(db.String(120))
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    last_used_at = db.Column(db.DateTime)


class RecoveryCode(db.Model):
    """One-time backup codes for when the authenticator app is lost (hashed)."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    code_hash = db.Column(db.String(255), nullable=False)
    used_at = db.Column(db.DateTime)


class Passkey(db.Model):
    """A passkey's public key (the private key stays on the device)."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True, nullable=False)
    credential_id = db.Column(db.String(400), unique=True, nullable=False)  # base64url
    public_key = db.Column(db.LargeBinary, nullable=False)
    sign_count = db.Column(db.Integer, default=0, nullable=False)
    name = db.Column(db.String(60), nullable=False)
    transports = db.Column(db.String(100))
    synced = db.Column(db.Boolean, default=False, nullable=False)  # backed up to iCloud / Google etc.
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    last_used_at = db.Column(db.DateTime)


class LoginFailure(db.Model):
    """Failed sign-in attempts per address, for slowing down guessing."""
    id = db.Column(db.Integer, primary_key=True)
    ip = db.Column(db.String(64), index=True, nullable=False)
    at = db.Column(db.DateTime, default=utcnow, index=True, nullable=False)


class AuditLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    at = db.Column(db.DateTime, default=utcnow, index=True, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    action = db.Column(db.String(64), nullable=False)
    detail = db.Column(db.Text)
    ip = db.Column(db.String(64))

    user = db.relationship('User')


class Setting(db.Model):
    """Key/value settings. Secrets are stored Fernet-encrypted (see app.crypto)."""
    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text)
    encrypted = db.Column(db.Boolean, default=False, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)


# ---------------------------------------------------------------------------
# Copied from Actual (replaced on every sync; Actual stays the source of truth)
# ---------------------------------------------------------------------------

ACCOUNT_KINDS = {
    # kind: (label, group, is_liability)
    'checking': ('Checking', 'cash', False),
    'savings': ('Savings', 'cash', False),
    'credit': ('Credit card', 'debt', True),
    '401k': ('401(k) / 403(b) / TSP', 'retirement', False),
    'ira': ('Traditional IRA', 'retirement', False),
    'roth': ('Roth IRA', 'retirement', False),
    'hsa': ('HSA', 'investment', False),
    'brokerage': ('Taxable brokerage', 'investment', False),
    '529': ('529 college savings', 'investment', False),
    'mortgage': ('Mortgage', 'debt', True),
    'loan': ('Loan', 'debt', True),
    'property': ('Home / vehicle / property', 'property', False),
    'other': ('Other', 'other', False),
}
# Money in these isn't income or spending, even if Actual has the account on budget
INVESTMENT_KINDS = ('401k', 'ira', 'roth', 'hsa', 'brokerage', '529', 'property')
ACCOUNT_GROUPS = [
    ('cash', 'Cash'), ('retirement', 'Retirement'), ('investment', 'Investments'),
    ('property', 'Property'), ('debt', 'Debts'), ('other', 'Other'),
]


class Account(db.Model):
    id = db.Column(db.String(64), primary_key=True)  # Actual's account id
    name = db.Column(db.String(200), nullable=False)
    off_budget = db.Column(db.Boolean, default=False, nullable=False)
    closed = db.Column(db.Boolean, default=False, nullable=False)
    balance = db.Column(db.BigInteger, default=0, nullable=False)  # cents
    # Ours (kept across syncs): what kind of account it is and whose
    kind = db.Column(db.String(20), default='other', nullable=False)
    kind_confirmed = db.Column(db.Boolean, default=False, nullable=False)
    owner = db.Column(db.String(40), default='joint', nullable=False)
    include_in_net_worth = db.Column(db.Boolean, default=True, nullable=False)
    removed = db.Column(db.Boolean, default=False, nullable=False)  # gone from Actual
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    @property
    def kind_label(self):
        return ACCOUNT_KINDS.get(self.kind, ACCOUNT_KINDS['other'])[0]

    @property
    def group(self):
        return ACCOUNT_KINDS.get(self.kind, ACCOUNT_KINDS['other'])[1]


class CategoryGroup(db.Model):
    id = db.Column(db.String(64), primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    is_income = db.Column(db.Boolean, default=False, nullable=False)
    hidden = db.Column(db.Boolean, default=False, nullable=False)


class Category(db.Model):
    id = db.Column(db.String(64), primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    group_id = db.Column(db.String(64), db.ForeignKey('category_group.id'))
    is_income = db.Column(db.Boolean, default=False, nullable=False)
    hidden = db.Column(db.Boolean, default=False, nullable=False)

    group = db.relationship('CategoryGroup')


class Payee(db.Model):
    id = db.Column(db.String(64), primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    transfer_account_id = db.Column(db.String(64))


class Transaction(db.Model):
    """One row per transaction. Split transactions are stored as their parts
    (the parent row is kept with is_parent=True and left out of totals)."""
    id = db.Column(db.String(64), primary_key=True)
    account_id = db.Column(db.String(64), db.ForeignKey('account.id'), index=True, nullable=False)
    date = db.Column(db.Date, index=True, nullable=False)
    amount = db.Column(db.BigInteger, nullable=False)  # cents, negative = money out
    payee_id = db.Column(db.String(64), index=True)
    payee_name = db.Column(db.String(200))
    imported_payee = db.Column(db.String(300))
    category_id = db.Column(db.String(64), index=True)
    notes = db.Column(db.Text)
    cleared = db.Column(db.Boolean, default=False, nullable=False)
    transfer_id = db.Column(db.String(64))
    parent_id = db.Column(db.String(64), index=True)
    is_parent = db.Column(db.Boolean, default=False, nullable=False)
    starting_balance = db.Column(db.Boolean, default=False, nullable=False)

    account = db.relationship('Account')
    category = db.relationship('Category', foreign_keys=[category_id],
                               primaryjoin='Transaction.category_id == Category.id')


class BalanceSnapshot(db.Model):
    """Each account's balance as of a sync, one row per account per day.
    Investment balances move without transactions, so these give the real
    history from the day the app was installed."""
    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.String(64), db.ForeignKey('account.id'), index=True, nullable=False)
    date = db.Column(db.Date, index=True, nullable=False)
    balance = db.Column(db.BigInteger, nullable=False)

    __table_args__ = (db.UniqueConstraint('account_id', 'date'),)


class SyncRun(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    started_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    finished_at = db.Column(db.DateTime)
    status = db.Column(db.String(16), default='running', nullable=False)  # running/ok/error
    trigger = db.Column(db.String(16), default='schedule')  # schedule/manual/test
    message = db.Column(db.Text)
    accounts = db.Column(db.Integer, default=0)
    transactions = db.Column(db.Integer, default=0)
    server_version = db.Column(db.String(32))


# ---------------------------------------------------------------------------
# Watchdog (phase 2)
# ---------------------------------------------------------------------------

SEVERITIES = {'info': 1, 'warning': 2, 'serious': 3}


class Flag(db.Model):
    """Something the watchdog wants a person to look at."""
    id = db.Column(db.Integer, primary_key=True)
    # Same event never flagged twice, however many times it's synced
    fingerprint = db.Column(db.String(200), unique=True, nullable=False)
    kind = db.Column(db.String(32), index=True, nullable=False)
    severity = db.Column(db.String(10), default='info', nullable=False)
    title = db.Column(db.String(300), nullable=False)
    detail = db.Column(db.Text)
    # What it's about (any of these may be empty)
    transaction_id = db.Column(db.String(64))
    related_ids = db.Column(db.Text)  # comma-separated transaction ids
    payee_key = db.Column(db.String(200), index=True)
    account_id = db.Column(db.String(64))
    amount = db.Column(db.BigInteger)  # cents
    event_date = db.Column(db.Date)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    # open / ok (looked fine) / expected (don't flag this payee again) / problem (following up)
    status = db.Column(db.String(10), default='open', index=True, nullable=False)
    note = db.Column(db.Text)
    resolved_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    resolved_at = db.Column(db.DateTime)
    # None = not sent; set when notifications went out (or were skipped on purpose)
    notified_at = db.Column(db.DateTime)

    resolved_by = db.relationship('User')

    @property
    def severity_rank(self):
        return SEVERITIES.get(self.severity, 1)


class Suppression(db.Model):
    """'This is expected': don't raise this kind of flag for this payee again."""
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(32), nullable=False)
    payee_key = db.Column(db.String(200), nullable=False)
    label = db.Column(db.String(200))
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    created_by = db.relationship('User')
    __table_args__ = (db.UniqueConstraint('kind', 'payee_key'),)


class NotificationLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    at = db.Column(db.DateTime, default=utcnow, index=True, nullable=False)
    channel = db.Column(db.String(20), nullable=False)  # ha / email
    ok = db.Column(db.Boolean, default=True, nullable=False)
    summary = db.Column(db.String(300))
    error = db.Column(db.Text)


# ---------------------------------------------------------------------------
# Investments (phase 3)
# ---------------------------------------------------------------------------

ASSET_CLASSES = [
    ('us', 'US stocks'), ('intl', 'International stocks'), ('bond', 'Bonds'),
    ('cash', 'Cash & money market'), ('real_estate', 'Real estate'), ('other', 'Other'),
]


class InvestLink(db.Model):
    """An account seen through SimpleFIN, and which Actual account it is."""
    sf_account_id = db.Column(db.String(200), primary_key=True)
    sf_name = db.Column(db.String(200), nullable=False)
    org = db.Column(db.String(200))
    actual_account_id = db.Column(db.String(64), db.ForeignKey('account.id'))
    balance = db.Column(db.BigInteger)  # cents
    holdings_count = db.Column(db.Integer, default=0, nullable=False)
    keys_seen = db.Column(db.String(500))  # which fields the bank sent, for troubleshooting
    last_seen = db.Column(db.DateTime, default=utcnow)

    account = db.relationship('Account')


class Holding(db.Model):
    """One position: a fund or stock in an account."""
    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.String(64), db.ForeignKey('account.id'), index=True)  # Actual account
    source = db.Column(db.String(12), nullable=False)  # simplefin / csv / manual
    sf_account_id = db.Column(db.String(200))
    symbol = db.Column(db.String(32))
    description = db.Column(db.String(300))
    shares = db.Column(db.Float)
    market_value = db.Column(db.BigInteger, nullable=False)  # cents
    cost_basis = db.Column(db.BigInteger)  # cents, if known
    as_of = db.Column(db.Date)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    account = db.relationship('Account')

    @property
    def key(self):
        return (self.symbol or self.description or '').upper().strip()


class FundInfo(db.Model):
    """What a fund holds and what it costs. Built-in entries for common funds,
    plus whatever you fill in for the rest."""
    symbol = db.Column(db.String(32), primary_key=True)
    name = db.Column(db.String(200))
    # Percent of the fund in each asset class (adds up to 100)
    us = db.Column(db.Float, default=0, nullable=False)
    intl = db.Column(db.Float, default=0, nullable=False)
    bond = db.Column(db.Float, default=0, nullable=False)
    cash = db.Column(db.Float, default=0, nullable=False)
    real_estate = db.Column(db.Float, default=0, nullable=False)
    other = db.Column(db.Float, default=0, nullable=False)
    expense_ratio = db.Column(db.Float)  # percent per year, e.g. 0.03
    single_stock = db.Column(db.Boolean, default=False, nullable=False)
    target_year = db.Column(db.Integer)  # target-date funds: mix follows the year
    source = db.Column(db.String(10), default='user', nullable=False)  # builtin / user
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)


# ---------------------------------------------------------------------------
# Receipts and category suggestions (phase 3)
# ---------------------------------------------------------------------------

class ReceiptOrder(db.Model):
    """An order confirmation read from email, and the transaction it paid for."""
    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.String(300), unique=True, nullable=False)
    store = db.Column(db.String(60), nullable=False)
    order_ref = db.Column(db.String(80))
    order_date = db.Column(db.Date, nullable=False)
    subject = db.Column(db.String(300))
    total = db.Column(db.BigInteger)     # cents
    tax = db.Column(db.BigInteger)
    shipping = db.Column(db.BigInteger)
    transaction_id = db.Column(db.String(64), index=True)
    match_kind = db.Column(db.String(10))  # auto / manual
    # new -> queued (approved, waiting to be written) -> applied | failed; or ignored
    status = db.Column(db.String(10), default='new', index=True, nullable=False)
    result = db.Column(db.Text)
    decided_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    decided_at = db.Column(db.DateTime)
    fetched_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    items = db.relationship('ReceiptItem', backref='order', cascade='all, delete-orphan',
                            order_by='ReceiptItem.id')
    decided_by = db.relationship('User')


class ReceiptItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('receipt_order.id'), nullable=False)
    name = db.Column(db.String(300), nullable=False)
    quantity = db.Column(db.Integer, default=1, nullable=False)
    price = db.Column(db.BigInteger, nullable=False)  # cents, for the whole line
    category_id = db.Column(db.String(64))  # suggested, then chosen
    included = db.Column(db.Boolean, default=True, nullable=False)  # in this charge
    department = db.Column(db.String(80))  # the store's own department, when the receipt has one
    # How the category was picked (see receipts.suggest): table / rule / dept / words /
    # catchall / keyword / charge (just the charge's category) / claude / asked (Claude couldn't tell)
    source = db.Column(db.String(10))
    reason = db.Column(db.String(200))  # Claude's few words, when it picked


class CategoryHint(db.Model):
    """Learned from approvals: a word in an item name -> a category."""
    id = db.Column(db.Integer, primary_key=True)
    word = db.Column(db.String(60), index=True, nullable=False)
    category_id = db.Column(db.String(64), nullable=False)
    count = db.Column(db.Integer, default=1, nullable=False)
    __table_args__ = (db.UniqueConstraint('word', 'category_id'),)


# ---------------------------------------------------------------------------
# Claude (phase 5)
# ---------------------------------------------------------------------------

class AiCall(db.Model):
    """Every request sent to Claude: what for, size and estimated cost (no content)."""
    id = db.Column(db.Integer, primary_key=True)
    at = db.Column(db.DateTime, default=utcnow, index=True, nullable=False)
    feature = db.Column(db.String(20), nullable=False)  # report / ask / explain
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    model = db.Column(db.String(40))
    input_tokens = db.Column(db.Integer, default=0, nullable=False)
    output_tokens = db.Column(db.Integer, default=0, nullable=False)
    cost_cents = db.Column(db.Float, default=0, nullable=False)
    ok = db.Column(db.Boolean, default=True, nullable=False)
    error = db.Column(db.String(300))

    user = db.relationship('User')


class AiReport(db.Model):
    """A monthly report, stored as the structured JSON Claude returned."""
    id = db.Column(db.Integer, primary_key=True)
    month = db.Column(db.String(7), unique=True, nullable=False)  # YYYY-MM
    data = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    sent_at = db.Column(db.DateTime)


class AiQuestion(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    question = db.Column(db.Text, nullable=False)
    answer = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow, index=True, nullable=False)

    user = db.relationship('User')


class AiNote(db.Model):
    """Claude's explanation of an alert or a transaction, kept so it's asked once."""
    id = db.Column(db.Integer, primary_key=True)
    subject = db.Column(db.String(80), unique=True, nullable=False)  # flag:<id> / txn:<id>
    text = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class CategorySuggestion(db.Model):
    """Claude's suggested category for a transaction, waiting for someone to
    approve it (then written to Actual) or dismiss it. One row per transaction:
    asking again or re-checking reuses it."""
    id = db.Column(db.Integer, primary_key=True)
    transaction_id = db.Column(db.String(64), unique=True, nullable=False)
    # uncategorized: it had no category; recheck: it had one and Claude would change it;
    # merchant: same merchant as an approved change
    kind = db.Column(db.String(12), default='uncategorized', nullable=False)
    from_category_id = db.Column(db.String(64))  # its category when suggested
    category_id = db.Column(db.String(64))   # None: Claude couldn't tell
    confidence = db.Column(db.String(10), default='low', nullable=False)  # high / medium / low
    reason = db.Column(db.String(300))
    # new -> queued -> applied | failed; or dismissed; resolved = categorized in Actual meanwhile
    status = db.Column(db.String(10), default='new', index=True, nullable=False)
    result = db.Column(db.String(300))
    decided_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    decided_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    decided_by = db.relationship('User')
