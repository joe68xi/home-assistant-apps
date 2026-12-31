# Home Assistant apps

## Groceries

Compares Woolworths, Coles and ALDI prices, splits one shopping list by store, and tracks pantry stock by barcode. See the [guide](groceries/DOCS.md) and [what's changed](groceries/CHANGELOG.md).

## Install

In the Home Assistant app store, choose **⋮ > Repositories** and add this repository's address, then install **Groceries**, start it, and turn on **Auto-update** and **Show in sidebar**.

- **If this repository is public:** `https://github.com/joe68xi/home-assistant-apps`
- **If it's private:** `https://joe68xi:TOKEN@github.com/joe68xi/home-assistant-apps`, where `TOKEN` is a GitHub fine-grained access token with read-only **Contents** access to this repository alone. Never save the real token in this repository.

Home Assistant identifies the app by the full address. If the address changes, including when a token is replaced or the repository goes from private to public, Groceries installs as a new app and its items have to be moved with **Copy backup**.

## Releasing a new version

Change `version` in `groceries/config.yaml` and add an entry to `groceries/CHANGELOG.md`. Home Assistant only offers an update when that version number changes.
