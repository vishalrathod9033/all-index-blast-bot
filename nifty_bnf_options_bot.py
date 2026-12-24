name: NIFTY BankNifty Options Bot

on:
  workflow_dispatch:
    inputs:
      mode:
        description: "Run mode (live / test)"
        required: false
        default: "live"
        type: choice
        options:
          - live
          - test

concurrency:
  group: nifty-bnf-options
  cancel-in-progress: false

jobs:
  options-bot:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Setup Python 3.11
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install dependencies
        run: pip install -r requirements.txt

      - name: Restore daily sent option alerts cache
        uses: actions/cache@v4
        with:
          path: sent_options_today.json
          key: opt-sent-${{ github.run_id }}
          restore-keys: |
            opt-sent-

      - name: Run NIFTY & BankNifty Options Bot
        env:
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
          UPSTOX_ANALYTICS_TOKEN: ${{ secrets.UPSTOX_ANALYTICS_TOKEN }}
          CAPITAL: ${{ vars.CAPITAL || '100000' }}
          RUN_MODE: ${{ inputs.mode || 'live' }}
        run: python nifty_bnf_options_bot.py
