# Family Finance for Windows

A private household finance app that works on top of [Actual Budget](https://actualbudget.org)
for Windows: spending charts, bill and balance alerts, retirement planning, investments and
receipts. It runs on your own PC, in its own window, and keeps its data there.

## Install

1. Download `FamilyFinance-Setup-x.y.z.exe` from the Releases page and run it. One file for
   Intel/AMD and ARM PCs, Windows 10 (1809) or newer. Nothing else is needed and it asks for
   no administrator rights. It offers to install Actual if you don't have it.
   - It isn't signed, so Windows may warn about an unknown publisher: More info, Run anyway.
2. Open **Family Finance** from the Start menu. The first start can take a minute or two.
3. Create your account. You'll need an authenticator app on your phone for the sign-in code.
4. In Actual, keep your budget on its local server and copy the **Sync ID** from its settings
   (advanced settings).
5. In Family Finance, go to **Settings → Actual**, enter the local server's password and the
   Sync ID, and test it. The address is filled in if Actual is open.

Then set each account's type and owner under **Accounts**, and fill in **Plan → Your details**.

## What it does

- **Spending:** charts by group, category and merchant for any period, by person; click a
  piece to look inside it.
- **Alerts:** possible duplicate charges, price increases, unusual amounts, low balance ahead,
  late paychecks, transfers counted as spending. By email or Home Assistant if you set it up.
- **Plan:** will retirement savings last (2,000 simulated markets), Social Security timing,
  Roth conversions, debts.
- **Investments:** mix, fees and drift from your target.
- **Receipts:** order emails and Wegmans receipts matched to card charges and split by category.
- **Claude (optional, your own Anthropic API key):** monthly report, questions, category
  suggestions, receipt photos. Off until you turn it on.

It changes your budget in Actual only when you approve something, or for exact receipt
matches if you leave automatic approval on (Review page).

## Privacy

Everything is stored on your PC in `%LOCALAPPDATA%\Family Finance`, and only your PC can open
the app. Saved passwords and keys are encrypted. Data leaves the PC only for the services you
set up yourself. Claude gets summaries, merchant names and amounts for what you ask it to do,
never account names or numbers.

## Good to know

- **State income tax:** New York and South Carolina are worked out from their 2026 rules. For
  any other state, enter a flat rate under Plan → Your details; it's 0 until you do.
- The plan covers federal tax as of 2026 and has simplifications; they're listed on the page.
- Closing the window stops the app, including its 4-hourly sync. Actual has to be open to sync.
- **Update:** run the newer installer. **Uninstall:** Windows Settings → Apps; it asks before
  deleting your data.
- **Back up:** Settings → Backups makes encrypted copies and shows how to restore one.

This is a planning tool made for personal use. It isn't financial, tax or investment advice,
and comes with no warranty. It isn't affiliated with Actual Budget, Wegmans, Anthropic or any
bank or store.

## Run or build it from the code

Needs Python 3.14 and Node 24.

    git clone <this repository> family-finance
    cd family-finance
    py -3.14 -m venv venv
    venv\Scripts\python -m pip install -r requirements-windows.txt pytest
    cd actual
    npm ci
    cd ..
    venv\Scripts\python -m pytest -q
    venv\Scripts\python windows\launch.py --home C:\family-finance-dev

The installer is built by `windows/build.py` and `windows/installer.iss` (Inno Setup). Pushing
a tag that matches `windows/version.txt`, such as `v1.1.1`, makes GitHub test it, build it,
check that it installs and runs, and publish it as a release.

## License

[MIT](LICENSE). The installer also contains Python, Node.js and open-source packages under
their own licenses, which are included with them.
