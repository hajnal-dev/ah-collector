# AH Collector

Collects World of Warcraft: Forever auction house prices from the official Blizzard Game Data API
and feeds them to the **AH Ward** addon (via a small `AHFigyelo_Data` addon).

* Runs on GitHub Actions every 20 minutes (free for public repositories) - your PC can stay off.
* Publishes the last 48 hours of prices as `Data.lua` on the `data` branch.
* A small script on your PC downloads that file into your WoW folder.

Your Blizzard Client ID and Secret are stored only as GitHub repository **secrets**
(`BLIZZARD_CLIENT_ID`, `BLIZZARD_CLIENT_SECRET`). Never commit them.

See `CLOUD_SETUP.txt` in the AHCollector package for the step by step setup.

Auction data comes from the Blizzard Entertainment Game Data API.
