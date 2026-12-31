# Groceries

Compares Woolworths, Coles and ALDI, splits one shopping list by store, and tracks pantry stock by barcode.

## Updates

Turn on **Auto-update** on the app's **Info** tab. Home Assistant waits at least a day after it finds a new version before installing it by itself, so allow up to two days. To get a version sooner, open the app store, choose **⋮ > Check for updates**, then open Groceries and press **Update**.

The version you're running shows beside each page title. A page left open reloads itself after an update.

## Moving from the hand-copied version

The copy installed from GitHub is a separate app with its own data. On a computer:

1. In the old Groceries, open **Settings > Copy backup**. Paste it into Notepad and save it as `groceries.json`.
2. **Stop** the old app, so the two don't both change your to-do lists.
3. Start the new Groceries, open **Settings > Restore from file** and choose `groceries.json`.
4. If you use a WhichGrocer key, enter it again in the new app's **Configuration** tab. Backups don't include it.
5. Check your items and stock are there, then uninstall the old app.

## Current Woolworths and Coles prices (optional)

The free product list can fall behind for these two stores. The app marks those prices as old. To look up current ones:

1. Get an API key from whichgrocer.com/developers.
2. Paste it into **Configuration > whichgrocer_api_key** and save.
3. Restart the app, then use **Check current prices**.

Each product checked costs one WhichGrocer credit. Nothing is checked until you press the button.

## To-do lists

1. In Home Assistant, go to **Settings > Devices & services > Add integration > Local to-do** and make a list for each store.
2. In Groceries, open **Settings** and choose the list for each store.

The app only changes items it added.

## What leaves your network

- Price files are downloaded from GitHub (the Restock prices project, for personal use).
- Unknown barcodes are looked up at Open Food Facts. Only the barcode is sent.
- Product pictures load from the stores' own picture servers.
- WhichGrocer is contacted only if you add a key and press the button.

Your items, stock and lists stay in Home Assistant and are included in its backups.
