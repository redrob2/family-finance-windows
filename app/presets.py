"""What this copy of the app starts out knowing about the household using it.

Change it to fit yours, or leave it: everything here can be set in the app.
"""

# Employer contribution formulas that can be switched on with one checkbox under
# Plan -> Your details. When one is on, it replaces the person's own match and
# automatic-contribution fields. For example:
#
#     'my_employer': {
#         'label': 'My Employer contribution',
#         'description': '4% of pay under 50, 6% from 50; plus a 50% match on up to 6% of pay.',
#         'base_tiers': [[0, 4], [50, 6]],   # automatic, % of pay from that age
#         'match_pct': 50,
#         'match_up_to': 6,
#     },
EMPLOYER_PLANS = {}

# State the retirement plan assumes until it's changed under Plan -> Your details:
# 'NY' or 'SC' works out that state's tax; 'other' is a flat rate you enter (0 until you do)
TAX_STATE = 'other'

EXAMPLE_QUESTIONS = [
    'Why was last month higher than usual?',
    'Which subscriptions could we cut?',
    'How much do we spend on groceries, and is it going up?',
    'Can one of us go part-time at 58?',
    'What changed in our net worth over the last 3 months?',
]
