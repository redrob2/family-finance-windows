"""What funds hold and cost.

The built-in table covers widely held index funds, ETFs and money markets.
Expense ratios change from time to time: these are approximate starting
points, and any fund can be corrected on the Holdings page (your entry wins).
Unknown funds are guessed from their name and marked for you to check.
"""
import re
from datetime import date

from .extensions import db
from .models import FundInfo

US, INTL, BOND, CASH, RE = 'us', 'intl', 'bond', 'cash', 'real_estate'

# symbol: (name, {class: percent}, expense ratio %)
BUILTIN = {
    # US total market / large cap
    'VTI': ('Vanguard Total Stock Market ETF', {US: 100}, 0.03),
    'VTSAX': ('Vanguard Total Stock Market Index Admiral', {US: 100}, 0.04),
    'VOO': ('Vanguard S&P 500 ETF', {US: 100}, 0.03),
    'VFIAX': ('Vanguard 500 Index Admiral', {US: 100}, 0.04),
    'VFFSX': ('Vanguard 500 Index Institutional Select', {US: 100}, 0.01),
    'FXAIX': ('Fidelity 500 Index', {US: 100}, 0.015),
    'FSKAX': ('Fidelity Total Market Index', {US: 100}, 0.015),
    'FZROX': ('Fidelity ZERO Total Market Index', {US: 100}, 0.0),
    'FNILX': ('Fidelity ZERO Large Cap Index', {US: 100}, 0.0),
    'SWTSX': ('Schwab Total Stock Market Index', {US: 100}, 0.03),
    'SWPPX': ('Schwab S&P 500 Index', {US: 100}, 0.02),
    'SCHB': ('Schwab U.S. Broad Market ETF', {US: 100}, 0.03),
    'SCHX': ('Schwab U.S. Large-Cap ETF', {US: 100}, 0.03),
    'ITOT': ('iShares Core S&P Total U.S. Stock Market ETF', {US: 100}, 0.03),
    'IVV': ('iShares Core S&P 500 ETF', {US: 100}, 0.03),
    'SPY': ('SPDR S&P 500 ETF', {US: 100}, 0.09),
    'SPLG': ('SPDR Portfolio S&P 500 ETF', {US: 100}, 0.02),
    'QQQ': ('Invesco QQQ (Nasdaq-100)', {US: 100}, 0.20),
    'QQQM': ('Invesco Nasdaq 100 ETF', {US: 100}, 0.15),
    'VGT': ('Vanguard Information Technology ETF', {US: 100}, 0.09),
    'VUG': ('Vanguard Growth ETF', {US: 100}, 0.04),
    'VTV': ('Vanguard Value ETF', {US: 100}, 0.04),
    'SCHD': ('Schwab U.S. Dividend Equity ETF', {US: 100}, 0.06),
    'VIG': ('Vanguard Dividend Appreciation ETF', {US: 100}, 0.05),
    # US mid / small
    'VO': ('Vanguard Mid-Cap ETF', {US: 100}, 0.04),
    'VB': ('Vanguard Small-Cap ETF', {US: 100}, 0.05),
    'VXF': ('Vanguard Extended Market ETF', {US: 100}, 0.05),
    'FSMAX': ('Fidelity Extended Market Index', {US: 100}, 0.035),
    'IJH': ('iShares Core S&P Mid-Cap ETF', {US: 100}, 0.05),
    'IJR': ('iShares Core S&P Small-Cap ETF', {US: 100}, 0.06),
    'AVUV': ('Avantis U.S. Small Cap Value ETF', {US: 100}, 0.25),
    # International
    'VXUS': ('Vanguard Total International Stock ETF', {INTL: 100}, 0.05),
    'VTIAX': ('Vanguard Total International Stock Index Admiral', {INTL: 100}, 0.09),
    'VEA': ('Vanguard Developed Markets ETF', {INTL: 100}, 0.03),
    'VWO': ('Vanguard Emerging Markets ETF', {INTL: 100}, 0.07),
    'FTIHX': ('Fidelity Total International Index', {INTL: 100}, 0.06),
    'FZILX': ('Fidelity ZERO International Index', {INTL: 100}, 0.0),
    'FSPSX': ('Fidelity International Index', {INTL: 100}, 0.035),
    'SWISX': ('Schwab International Index', {INTL: 100}, 0.06),
    'SCHF': ('Schwab International Equity ETF', {INTL: 100}, 0.06),
    'IXUS': ('iShares Core MSCI Total International Stock ETF', {INTL: 100}, 0.07),
    'IEFA': ('iShares Core MSCI EAFE ETF', {INTL: 100}, 0.07),
    'IEMG': ('iShares Core MSCI Emerging Markets ETF', {INTL: 100}, 0.09),
    # Global
    'VT': ('Vanguard Total World Stock ETF', {US: 62, INTL: 38}, 0.06),
    # Bonds
    'BND': ('Vanguard Total Bond Market ETF', {BOND: 100}, 0.03),
    'VBTLX': ('Vanguard Total Bond Market Index Admiral', {BOND: 100}, 0.04),
    'BNDX': ('Vanguard Total International Bond ETF', {BOND: 100}, 0.07),
    'AGG': ('iShares Core U.S. Aggregate Bond ETF', {BOND: 100}, 0.03),
    'FXNAX': ('Fidelity U.S. Bond Index', {BOND: 100}, 0.025),
    'SWAGX': ('Schwab U.S. Aggregate Bond Index', {BOND: 100}, 0.04),
    'SCHZ': ('Schwab U.S. Aggregate Bond ETF', {BOND: 100}, 0.03),
    'VGIT': ('Vanguard Intermediate-Term Treasury ETF', {BOND: 100}, 0.04),
    'VTIP': ('Vanguard Short-Term Inflation-Protected Securities ETF', {BOND: 100}, 0.04),
    'SGOV': ('iShares 0-3 Month Treasury Bond ETF', {CASH: 100}, 0.09),
    'BIL': ('SPDR Bloomberg 1-3 Month T-Bill ETF', {CASH: 100}, 0.14),
    # Real estate
    'VNQ': ('Vanguard Real Estate ETF', {RE: 100}, 0.13),
    'VGSLX': ('Vanguard Real Estate Index Admiral', {RE: 100}, 0.13),
    'FSRNX': ('Fidelity Real Estate Index', {RE: 100}, 0.07),
    # Money market / cash sweep
    'VMFXX': ('Vanguard Federal Money Market', {CASH: 100}, 0.11),
    'VUSXX': ('Vanguard Treasury Money Market', {CASH: 100}, 0.09),
    'SPAXX': ('Fidelity Government Money Market', {CASH: 100}, 0.42),
    'FDRXX': ('Fidelity Government Cash Reserves', {CASH: 100}, 0.37),
    'FZFXX': ('Fidelity Treasury Money Market', {CASH: 100}, 0.42),
    'SWVXX': ('Schwab Value Advantage Money Fund', {CASH: 100}, 0.34),
    'CORE': ('Cash sweep', {CASH: 100}, 0.0),
    # Balanced
    'VBIAX': ('Vanguard Balanced Index Admiral', {US: 60, BOND: 40}, 0.07),
    'AOR': ('iShares Core 60/40 Balanced Allocation ETF', {US: 36, INTL: 24, BOND: 40}, 0.15),
}

# Target-date fund families: (pattern on symbol or name, expense ratio %)
TARGET_DATE = [
    (r'^VFF|^VTT|^VTH|^VTI[NV]X|^VFIFX|^VFORX|^VTWNX|^VTXVX|^VLXVX|^VSVNX|^VTTVX|vanguard target retirement', 0.08),
    (r'freedom index|^FDEW|^FIPF|^FBIF|^FIHF', 0.12),
    (r'freedom\b(?! index)', 0.65),
    (r'schwab target index|^SWY', 0.08),
    (r'target ?date|target retirement|lifecycle|lifepath|retirement 20\d\d|20\d\d fund|\b20[2-7]\d\b.*(trust|fund|index|cit)', 0.30),
]

_STOCK_WORDS = re.compile(r'\b(inc|corp|corporation|co|company|holdings|plc|ltd|class [ab]|common stock|ord|adr)\b', re.I)


def target_date_mix(target_year, today=None):
    """Approximate glide path: about 90% stocks 25+ years out, easing to about
    50% at the target year. Stocks split 60/40 US/international."""
    today = today or date.today()
    years = target_year - today.year
    stocks = 90 if years >= 25 else max(30, 50 + years * 1.6) if years >= 0 else max(30, 50 + years * 2)
    stocks = round(stocks)
    return {US: round(stocks * 0.6), INTL: stocks - round(stocks * 0.6), BOND: 100 - stocks}


def seed_builtin():
    """Add any built-in funds not already in the table (user edits are kept)."""
    have = {s for (s,) in db.session.query(FundInfo.symbol)}
    for symbol, (name, mix, er) in BUILTIN.items():
        if symbol in have:
            continue
        db.session.add(FundInfo(symbol=symbol, name=name, expense_ratio=er, source='builtin',
                                **{k: float(v) for k, v in mix.items()}))


def guess(symbol, description):
    """Best guess for a fund not in the table. Returns (FundInfo, confident)."""
    text = f'{symbol or ""} {description or ""}'
    lower = text.lower()
    info = FundInfo(symbol=(symbol or description or '?').upper()[:32], name=description, source='guess')
    year = re.search(r'\b(20[2-7]\d)\b', text)
    for pattern, er in TARGET_DATE:
        if year and re.search(pattern, text, re.I):
            info.target_year = int(year.group(1))
            info.expense_ratio = er
            return info, False
    rules = [
        (r'money market|cash|sweep|treasury money|government money|core position', CASH),
        (r'bond|treasury|income|fixed|aggregate|tips|municipal|muni', BOND),
        (r'real estate|reit', RE),
        (r'international|intl|world ex|developed|emerging|foreign|global ex|eafe|ex-us|ex us', INTL),
        (r'500|total (stock )?market|large cap|mid cap|small cap|growth|value|s&p|dow|nasdaq|russell|equity|stock index', US),
    ]
    for pattern, cls in rules:
        if re.search(pattern, lower):
            setattr(info, cls, 100.0)
            return info, False
    if symbol and re.fullmatch(r'[A-Z]{1,5}', symbol) and (not description or _STOCK_WORDS.search(description)):
        info.us, info.single_stock, info.expense_ratio = 100.0, True, 0.0
        return info, False
    info.other = 100.0
    return info, False


CLASSES = (US, INTL, BOND, CASH, RE, 'other')


def mix_of(info):
    """{asset class: percent} for a fund; target-date funds follow their glide path."""
    if info.target_year:
        return target_date_mix(info.target_year)
    mix = {k: (getattr(info, k) or 0) for k in CLASSES}
    total = sum(mix.values())
    if total <= 0:
        return {'other': 100}
    return {k: v * 100 / total for k, v in mix.items() if v}


def info_for(holding, table):
    """FundInfo for a holding: yours or built-in, else a guess. Returns (info, known)."""
    info = table.get(holding.key)
    if info is not None:
        return info, True
    return guess(holding.symbol, holding.description)[0], False


def fund_table():
    return {f.symbol.upper(): f for f in FundInfo.query.all()}
