# Copy Bot Setup (about 10 minutes, on github.com)

Use a **new, separate repository** from the BTC bot.

1. Click **+** (top right) → **New repository** → name it `copy-bot` → **Public** → check **Add a README** → **Create**.
2. **Add file** → **Upload files** → drag in `copybot.py` → **Commit changes**.
3. **Add file** → **Create new file** → name it exactly `.github/workflows/copybot.yml` → paste in everything from `copybot.yml` → **Commit changes**.
4. **Settings** → **Actions** → **General** → **Workflow permissions** → **Read and write permissions** → **Save**.
5. **Actions** tab → **Copy bot** → **Run workflow**.

The first run takes 5–15 minutes because it grades hundreds of wallets. After that, it checks every 10 minutes.

**Turn on your live dashboard (2 minutes):**
- **Settings** → **Pages** → under **Branch**, pick **main** and **/ (root)** → **Save**.
- About 5 minutes after the bot's first run, your dashboard is live at `https://YOUR-USERNAME.github.io/copy-bot/`.
- Open it on your phone → Share → **Add to Home Screen**. Now it's an app icon you can tap anytime.
- It updates every 10 minutes and shows your bankroll, today's profit, the bankroll chart, and every bet.
- Note: since the repo is public, anyone with the link could see it. It's paper money for now, so that's fine.

**What you'll see:**
- `scorecard.md`: your results, how each wallet is doing for you, and who you're following.
- `copies.csv`: every paper copy.
- `wallets.json`: the 20 wallets being followed (rebuilt daily).

**Want to follow a specific wallet?** Create a file called `wallets_manual.txt` and paste wallet addresses (0x...) in it, one per line.

**Red X on a run?** Click it, copy the error, and paste it to Claude.
