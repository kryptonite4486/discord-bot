# Branding

Drawn by `scripts/make_branding.py` in the style of `assets/skus/`. To change
anything, edit the script and run it again; it also updates the website's
copies in `site/img/`.

| File | Size | Where it goes |
|---|---|---|
| `icon.png` | 1024 × 1024 | The app's icon and the bot's avatar |
| `banner.png` | 1360 × 480 | The bot's profile banner |
| `support-server-icon.png` | 1024 × 1024 | The support server's icon |
| `link-preview.png` | 1200 × 630 | The website's link preview (`site/img/`) |

## Applying them

1. **App icon.** [Developer Portal](https://discord.com/developers/applications)
   → LastZ Assistant → **General Information** → App Icon → `icon.png` → Save.
2. **Bot avatar and banner.** Same app → **Bot** → Icon → `icon.png`, and
   Banner → `banner.png` → Save. The bot's avatar is separate from the app icon.
3. **Support server.** In Discord, server name → **Server Settings** → Server
   Profile → upload `support-server-icon.png` → Save.
4. **Website.** Promote the branch, then deploy `site/` (main README, "Policy site").

Discord may take a while to show a new image everywhere. The testing bot can
keep its default avatar, so the two are easy to tell apart.
