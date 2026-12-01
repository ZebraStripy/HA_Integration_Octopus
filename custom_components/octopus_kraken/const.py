"""Constants for the Octopus Kraken integration."""
from datetime import timedelta

# Folder name, manifest "domain" and this must all match. Deliberately different
# from BottleCapDave's "octopus_energy" so the two can live side by side.
DOMAIN = "octopus_kraken"

CONF_ACCOUNT = "account_number"
CONF_API_KEY = "api_key"

REST_BASE = "https://api.octopus.energy/v1"
GRAPHQL_URL = "https://api.octopus.energy/v1/graphql/"

# Campaign slugs for customerFlexibilityCampaignEvents. Taken from how Predbat
# queries them; Octopus does not publish a list, so if Power Up windows never
# appear, this is the first thing to check.
SLUG_POWER_DOWN = "octoplus-saving-sessions"
SLUG_POWER_UP = "free_electricity"

# Polling. Rates and tariff discovery are cached much more aggressively than
# these intervals suggest - see the coordinators.
RATES_POLL = timedelta(minutes=30)
CONSUMPTION_POLL = timedelta(minutes=30)
GRAPHQL_POLL = timedelta(minutes=15)

# Agile-style tariffs publish tomorrow's prices around 16:00 local time.
TOMORROW_RATES_FROM_HOUR = 16
RATES_MAX_AGE = timedelta(hours=6)
METER_INFO_MAX_AGE = timedelta(hours=6)
