# gw2-trading-post
Bilingual Guild Wars 2 Trading Post prices and five years of market history for the Guild Wars 2 Guide.

The [Trading Post](https://trade.guildwar.win/) refreshes daily at 08:17 Korea time. GitHub Actions downloads the latest verified app release, reads current prices and orders from ArenaNet, then publishes both languages together. Existing Korean item names come from the public catalog. A new item can appear in English immediately.

To refresh manually, open **Actions → Publish Trading Post → Run workflow** and leave both fields blank. To release a specific app build, select its release tag and expected SHA-256. The previous deployment stays online if collection or validation fails. Each successful collection saves that UTC day's prices and quantities in `observations/`. The next run combines them with the five-year history shipped with the app.
