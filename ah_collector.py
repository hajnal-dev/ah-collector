"""
AH Collector - hourly Auction House data for the AH Ward addon (WoW: Forever)
===============================================================================

What does it do?
  - Every 10 minutes it checks the official Blizzard API for new Auction House data
    (Blizzard refreshes it roughly once an hour).
  - When there is new data it downloads all auctions of the selected houses
    (e.g. Alliance + Blackwater) and works out, per item, the lowest unit price and
    the total quantity.
  - The last 48 hours are written into a small "AHFigyelo_Data" addon in your WoW folder.
    AH Ward reads every missed hour when you log in / after /reload.

First start: python ah_collector.py
  -> asks for your Blizzard API key (Client ID / Secret) and the settings,
     saves them to settings.json and then keeps running.

Cloud mode (optional, the computer can be off while data is collected):
  - GitHub Actions runs "python ah_collector.py --cloud" on a schedule and publishes the
    finished Data.lua. On your PC this program only downloads it (see CLOUD_SETUP.txt).

Backup:
  - AH Ward's save file (WTF\\Account\\<account>\\SavedVariables\\AHFigyelo.lua) is copied to the
    "backups" folder after every change (the WoW folder is only read, never written).
  - Every copy of the last 24 hours is kept, older ones one per day for 14 days.
  - If the save suddenly becomes much smaller (e.g. empties), the earlier big copy is also put
    into "backups\\<account>\\PRESERVED"; nothing there is deleted automatically.

Options:
  python ah_collector.py                run continuously (checks every 10 minutes)
  python ah_collector.py --backup       copy the save file once and exit
  python ah_collector.py --once         run one round and exit
  python ah_collector.py --houses       list all auction houses of the region
  python ah_collector.py --cloud-url <url>   use the cloud data: this PC only downloads prices
  python ah_collector.py --cloud-off         back to collecting on this PC
  python ah_collector.py --cloud             (used by GitHub Actions) collect in the cloud

Only uses Python's built-in modules.
Auction data comes from the Blizzard Entertainment Game Data API.
"""

import base64
import glob
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from email.utils import parsedate_to_datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.path.join(BASE_DIR, "settings.json")
STATE = os.path.join(BASE_DIR, "state.json")                # Last-Modified values
SNAPSHOTS = os.path.join(BASE_DIR, "snapshots")
LOG = os.path.join(BASE_DIR, "collector.log")
CLOUD_STATE = os.path.join(BASE_DIR, "cloud_state.json")    # id of the last downloaded cloud file

CHECK_MINUTES = 10       # how often we look for new data
KEEP_HOURS = 48          # how many hours of data go into the addon
RULESET = 2              # any ruleset returns the same houses
DEFAULT_WOW_DIR = r"C:\Program Files (x86)\World of Warcraft\_forever_"

# Files and folders used by the earlier (Hungarian) version are renamed on start, nothing is lost.
OLD_NAMES = {
    "beallitasok.json": "settings.json",
    "allapot.json": "state.json",
    "pillanatkepek": "snapshots",
    "gyujto.log": "collector.log",
    "mentesek": "backups",
}


def migrate_old_names() -> None:
    for old, new in OLD_NAMES.items():
        old_path, new_path = os.path.join(BASE_DIR, old), os.path.join(BASE_DIR, new)
        if os.path.exists(old_path) and not os.path.exists(new_path):
            try:
                os.replace(old_path, new_path)
            except OSError:
                pass
    # backups\<account>\MEGORZOTT -> PRESERVED
    for old_dir in glob.glob(os.path.join(BASE_DIR, "backups", "*", "MEGORZOTT")):
        new_dir = os.path.join(os.path.dirname(old_dir), PRESERVED_DIR)
        if not os.path.exists(new_dir):
            try:
                os.replace(old_dir, new_dir)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Log: to the screen and to collector.log
# ---------------------------------------------------------------------------
def log(text: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {text}"
    try:
        print(line)
    except (UnicodeEncodeError, OSError):
        pass
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    # keep the log from growing forever: above 1 MB keep the second half
    if os.path.getsize(LOG) > 1_000_000:
        with open(LOG, encoding="utf-8") as f:
            lines = f.readlines()
        with open(LOG, "w", encoding="utf-8") as f:
            f.writelines(lines[len(lines) // 2:])


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Blizzard API
# ---------------------------------------------------------------------------
class Blizzard:
    def __init__(self, client_id: str, client_secret: str, region: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self.region = region
        self.token = None
        self.token_expires = 0

    def _token(self) -> str:
        if self.token and time.time() < self.token_expires - 60:
            return self.token
        credentials = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        request = urllib.request.Request(
            "https://oauth.battle.net/token",
            data=b"grant_type=client_credentials",
            headers={"Authorization": "Basic " + credentials,
                     "Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
        self.token = data["access_token"]
        self.token_expires = time.time() + data.get("expires_in", 3600)
        return self.token

    def get(self, path: str, modified_since=None):
        """Returns (status, Last-Modified, json). 304 = no new data."""
        params = urllib.parse.urlencode({"namespace": f"dynamic-forever-{self.region}",
                                         "locale": "en_GB" if self.region == "eu" else "en_US"})
        url = f"https://{self.region}.api.blizzard.com{path}?{params}"
        for attempt in range(4):
            headers = {"Authorization": "Bearer " + self._token()}
            if modified_since:
                headers["If-Modified-Since"] = modified_since
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as response:
                    return response.status, response.headers.get("Last-Modified"), json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as error:
                if error.code == 304:
                    return 304, modified_since, None
                if error.code == 401 and attempt == 0:
                    self.token = None
                    continue
                if error.code in (429, 500, 502, 503, 504) and attempt < 3:
                    time.sleep(2 ** attempt * 5)
                    continue
                raise
            except urllib.error.URLError:
                if attempt < 3:
                    time.sleep(2 ** attempt * 5)
                    continue
                raise
        raise RuntimeError("Request failed: " + path)

    def houses(self):
        """[(id, name, faction)] - all auction houses of the region."""
        _, _, data = self.get(f"/data/wow/ruleset/{RULESET}/auctions/")  # the trailing / is required
        result = []
        for h in (data or {}).get("auctions", []):
            house_id = h.get("id")
            if house_id is None:
                m = re.search(r"auctions/(\d+)", str((h.get("key") or {}).get("href", "")))
                house_id = int(m.group(1)) if m else None
            if house_id is not None:
                result.append((int(house_id), h.get("name", ""), faction_of(h.get("name", ""))))
        return sorted(result)


def faction_of(name: str) -> str:
    n = name.lower()
    if "alliance" in n:
        return "Alliance"
    if "horde" in n:
        return "Horde"
    return "Neutral"  # Blackwater


# ---------------------------------------------------------------------------
# Download one auction house and summarise it per item
# ---------------------------------------------------------------------------
def summarize(auctions):
    """{itemID: [lowest unit price, total quantity]}"""
    items = {}
    for a in auctions:
        item = a.get("item") or {}
        item_id = item.get("id")
        qty = a.get("quantity") or 1
        if a.get("unit_price"):
            unit = a["unit_price"]                  # stackable (commodity): price per piece
        elif a.get("buyout"):
            unit = a["buyout"] / qty                # other: the buyout is for the whole auction
        else:
            continue                                # bid-only auction, no buyout
        if not item_id or unit <= 0:
            continue
        unit = int(round(unit))
        entry = items.get(item_id)
        if entry is None:
            items[item_id] = [unit, qty]
        else:
            if unit < entry[0]:
                entry[0] = unit
            entry[1] += qty
    return items


def timestamp_of(last_modified):
    try:
        return int(parsedate_to_datetime(last_modified).timestamp())
    except (TypeError, ValueError):
        return int(time.time())


def download_house(api: Blizzard, house_id: int, state: dict):
    """A new snapshot (time, items) or None when there is no new data."""
    key = str(house_id)
    previous = state.get(key, {})
    base = f"/data/wow/ruleset/{RULESET}/auctions/{house_id}"
    st_a, lm_a, data_a = api.get(base, previous.get("lm_a"))
    st_c, lm_c, data_c = api.get(base + "/commodities", previous.get("lm_c"))
    if st_a == 304 and st_c == 304:
        return None
    # if only one of them changed, download the other one in full too
    if st_a == 304:
        st_a, lm_a, data_a = api.get(base)
    if st_c == 304:
        st_c, lm_c, data_c = api.get(base + "/commodities")
    auctions = list((data_a or {}).get("auctions") or [])
    if isinstance((data_a or {}).get("commodities"), list):
        auctions += data_a["commodities"]
    auctions += list((data_c or {}).get("auctions") or [])

    t = max(timestamp_of(lm_a), timestamp_of(lm_c))
    if t <= previous.get("t", 0):
        return None
    state[key] = {"lm_a": lm_a, "lm_c": lm_c, "t": t}
    return t, summarize(auctions)


# ---------------------------------------------------------------------------
# Storing snapshots (one JSON file per house per hour) and writing the addon file
# ---------------------------------------------------------------------------
def save_snapshot(house_id: int, t: int, items: dict) -> None:
    folder = os.path.join(SNAPSHOTS, str(house_id))
    os.makedirs(folder, exist_ok=True)
    write_json(os.path.join(folder, f"{t}.json"), {str(k): v for k, v in items.items()})
    # delete the old ones
    limit = time.time() - KEEP_HOURS * 3600
    for name in os.listdir(folder):
        if name.endswith(".json") and int(name[:-5]) < limit:
            os.remove(os.path.join(folder, name))


TOC_TEXT = ("## Interface: 16001\n## Title: AH Ward data\n"
            "## Notes: Written by AH Collector: hourly Auction House prices for AH Ward. "
            "Auction data from the Blizzard Entertainment Game Data API.\n## Author: AH Collector\n\nData.lua\n")
DATA_HEADER = "-- Written by AH Collector every hour. Do not edit.\n"


def data_lua_lines(houses: dict) -> list:
    """The lines of Data.lua: per house the snapshots in time order.
    The first one is complete, the others hold only the changed items (and the list of the vanished ones)."""
    parts = [DATA_HEADER,
             "-- Auction data from the Blizzard Entertainment Game Data API.\n",
             f"AHFigyeloHistory = {{ format = 1, written = {int(time.time())}, houses = {{\n"]
    for house_id, faction_name in sorted(houses.items()):
        folder = os.path.join(SNAPSHOTS, str(house_id))
        if not os.path.isdir(folder):
            continue
        times = sorted(int(n[:-5]) for n in os.listdir(folder) if n.endswith(".json"))
        if not times:
            continue
        parts.append(f'  [{house_id}] = {{ faction = "{faction_name}", snapshots = {{\n')
        previous = None
        for t in times:
            now = read_json(os.path.join(folder, f"{t}.json"), {})
            if previous is None:
                changed, gone, full = now, [], "true"
            else:
                changed = {k: v for k, v in now.items() if previous.get(k) != v}
                gone = [k for k in previous if k not in now]
                full = "false"
            items_text = ",".join(f"[{k}]={{{v[0]},{v[1]}}}" for k, v in changed.items())
            gone_text = ",".join(gone)
            parts.append(f"    {{ t = {t}, full = {full}, items = {{{items_text}}}, gone = {{{gone_text}}} }},\n")
            previous = now
        parts.append("  } },\n")
    parts.append("} }\n")
    return parts


def write_addon_files(wow_dir: str, data_text: str) -> None:
    """Writes the AHFigyelo_Data addon (the toc and Data.lua) into the WoW folder."""
    target = os.path.join(wow_dir, "Interface", "AddOns", "AHFigyelo_Data")
    os.makedirs(target, exist_ok=True)
    with open(os.path.join(target, "AHFigyelo_Data.toc"), "w", encoding="utf-8") as f:
        f.write(TOC_TEXT)
    path = os.path.join(target, "Data.lua")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(data_text)
    os.replace(tmp, path)  # replaced in one step, so WoW never sees a half-written file


def write_addon(wow_dir: str, houses: dict) -> None:
    write_addon_files(wow_dir, "".join(data_lua_lines(houses)))


# ---------------------------------------------------------------------------
# Cloud mode (GitHub Actions): the cloud collects, the PC only downloads the result
# ---------------------------------------------------------------------------
def cloud_round() -> None:
    """Runs in the cloud (GitHub Actions): keys come from environment variables, data goes to the 'data' folder.
    Result: data/Data.lua + data/.changed (when there was new data)."""
    global SNAPSHOTS, STATE, LOG
    data_dir = os.path.join(BASE_DIR, "data")
    os.makedirs(data_dir, exist_ok=True)
    SNAPSHOTS = os.path.join(data_dir, "snapshots")
    STATE = os.path.join(data_dir, "state.json")
    LOG = os.path.join(data_dir, "collector.log")
    try:
        client_id = os.environ["BLIZZARD_CLIENT_ID"].strip()
        client_secret = os.environ["BLIZZARD_CLIENT_SECRET"].strip()
    except KeyError as error:
        print(f"The {error} secret is missing from the GitHub settings.")
        sys.exit(1)
    region = os.environ.get("AH_REGION", "eu").strip() or "eu"
    houses = {}
    for part in os.environ.get("AH_HOUSES", "").split(","):     # e.g. "110:Alliance,117:Neutral"
        if ":" in part:
            house_id, faction = part.split(":", 1)
            if house_id.strip().isdigit():
                houses[house_id.strip()] = faction.strip() or "Neutral"
    if not houses:
        print("No auction house given (AH_HOUSES).")
        sys.exit(1)
    api = Blizzard(client_id, client_secret, region)
    new_data = cloud_collect(api, houses)
    if new_data:
        text = "".join(data_lua_lines({int(k): v for k, v in houses.items()}))
        tmp = os.path.join(data_dir, "Data.lua.tmp")
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.replace(tmp, os.path.join(data_dir, "Data.lua"))
        with open(os.path.join(data_dir, ".changed"), "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    log("Cloud: " + ("new data, Data.lua updated." if new_data else "no new data."))


def cloud_collect(api: Blizzard, houses: dict) -> bool:
    state = read_json(STATE, {})
    new_data = False
    errors = 0
    for house_id, faction in sorted(houses.items()):
        try:
            result = download_house(api, int(house_id), state)
        except Exception as error:  # noqa: BLE001 - one house failing must not stop the others
            log(f"Error at house {house_id} ({faction}): {error}")
            errors += 1
            continue
        if result is None:
            continue
        t, items = result
        save_snapshot(int(house_id), t, items)
        new_data = True
        log(f"{house_id} ({faction}): new data ({datetime.fromtimestamp(t):%m.%d. %H:%M}), {len(items)} items")
    write_json(STATE, state)
    if errors == len(houses):
        print("Every house failed, the run ends with an error.")
        sys.exit(1)
    return new_data


def cloud_valid(text: str) -> bool:
    """Is the downloaded Data.lua intact? (start and end are there and it holds a snapshot)"""
    return (text.startswith(DATA_HEADER[:20]) and "AHFigyeloHistory = {" in text[:400]
            and text.rstrip().endswith("} }") and "snapshots = {" in text)


def cloud_download(settings: dict) -> bool:
    """Downloads the finished Data.lua from the cloud into the AHFigyelo_Data addon. True when it was new."""
    url = settings.get("cloud_url")
    if not url:
        return False
    state = read_json(CLOUD_STATE, {})
    headers = {"User-Agent": "AH-Collector"}
    if state.get("etag") and state.get("url") == url:
        headers["If-None-Match"] = state["etag"]
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as response:
            raw = response.read()
            etag = response.headers.get("ETag")
    except urllib.error.HTTPError as error:
        if error.code == 304:
            return False
        log(f"Cloud download error: {error}")
        return False
    except (urllib.error.URLError, OSError) as error:
        log(f"Cloud download error (no internet?): {error}")
        return False
    text = raw.decode("utf-8", errors="replace")
    if not cloud_valid(text):
        log("The file from the cloud is not a valid Data.lua, the current one is left untouched.")
        return False
    write_addon_files(settings["wow_dir"], text)
    write_json(CLOUD_STATE, {"etag": etag, "url": url, "t": int(time.time())})
    log("Cloud data downloaded - visible in game after /reload.")
    return True


# ---------------------------------------------------------------------------
# Backup of AH Ward's save file (AHFigyelo.lua)
# The WoW folder is only READ; every copy goes into our own "backups" folder.
# ---------------------------------------------------------------------------
BACKUPS = os.path.join(BASE_DIR, "backups")
PRESERVED_DIR = "PRESERVED"
BACKUP_PATTERN = re.compile(r"^AHFigyelo_(\d{4}-\d\d-\d\d)_(\d\d-\d\d-\d\d)\.lua$")
BACKUP_QUIET_SECONDS = 30      # the file must not have changed for this long (WoW must not be writing it)
BACKUP_FULL_HOURS = 24         # every copy is kept for this many hours
BACKUP_DAILY_DAYS = 14         # beyond that one per day, for this many days
BACKUP_SHRINK_RATIO = 0.5      # if the new backup falls below this fraction of the earlier biggest: warn
BACKUP_SHRINK_MIN = 200_000    # ... but only if the earlier one was at least this big (bytes)
PRESERVED_MAX = 10
_last_backup_error = {}


def _backup_error(key: str, text: str) -> None:
    """The same error is not logged again and again (every 10 minutes)."""
    if _last_backup_error.get(key) != text:
        _last_backup_error[key] = text
        log(text)


def backup_sources(wow_dir: str):
    pattern = os.path.join(wow_dir, "WTF", "Account", "*", "SavedVariables", "AHFigyelo.lua")
    return sorted(glob.glob(pattern))


def _backup_list(folder: str):
    """[(timestamp, file name)] in time order, only files that follow our naming."""
    out = []
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for name in names:
        m = BACKUP_PATTERN.match(name)
        if not m:
            continue
        try:
            ts = datetime.strptime(m.group(1) + " " + m.group(2), "%Y-%m-%d %H-%M-%S").timestamp()
        except ValueError:
            continue
        out.append((ts, name))
    return sorted(out)


def _backup_thin_out(folder: str, now: float) -> None:
    """The last 24 hours all stay; of the older ones one per day (the latest); older than 14 days are deleted."""
    items = _backup_list(folder)
    per_day = {}
    to_delete = []
    for ts, name in items:
        age = now - ts
        if age <= BACKUP_FULL_HOURS * 3600:
            continue
        if age > BACKUP_DAILY_DAYS * 86400:
            to_delete.append(name)
            continue
        day = datetime.fromtimestamp(ts).date()
        if day in per_day:
            to_delete.append(per_day[day])   # the earlier one of that day is deleted, the later stays
        per_day[day] = name
    for name in to_delete:
        try:
            os.remove(os.path.join(folder, name))
        except OSError:
            pass


def _backup_preserve(folder: str, items) -> None:
    """The save got smaller: the biggest recent copy is also put into the PRESERVED folder."""
    if not items:
        return
    biggest = max(items, key=lambda e: os.path.getsize(os.path.join(folder, e[1])))
    target_dir = os.path.join(folder, PRESERVED_DIR)
    os.makedirs(target_dir, exist_ok=True)
    target = os.path.join(target_dir, biggest[1])
    if not os.path.exists(target):
        shutil.copy2(os.path.join(folder, biggest[1]), target)
    # at most PRESERVED_MAX files: the oldest is deleted
    between = _backup_list(target_dir)
    while len(between) > PRESERVED_MAX:
        oldest = between.pop(0)
        try:
            os.remove(os.path.join(target_dir, oldest[1]))
        except OSError:
            break


def backup_one_file(source: str, target_root: str, now: float = None) -> bool:
    """Copies the file if it changed. True when a new backup was made."""
    now = time.time() if now is None else now
    account = re.sub(r"[^\w#.\-]", "_", os.path.basename(os.path.dirname(os.path.dirname(source))))
    folder = os.path.join(target_root, account)

    try:
        st = os.stat(source)
    except OSError as error:
        _backup_error(source, f"Backup: cannot reach the file ({error})")
        return False
    if now - st.st_mtime < BACKUP_QUIET_SECONDS:
        return False                       # it was just written: we try again next round
    try:
        with open(source, "rb") as f:
            data = f.read()
    except OSError as error:
        _backup_error(source, f"Backup: cannot read the file ({error}); will try again later")
        return False
    try:
        st2 = os.stat(source)
    except OSError:
        return False
    if st2.st_mtime != st.st_mtime or st2.st_size != len(data):
        return False                       # it was written while we read: next round
    # integrity check: a proper save starts with "AHFigyeloDB" and ends with "}"
    if not (data.lstrip().startswith(b"AHFigyeloDB") and data.rstrip().endswith(b"}")):
        _backup_error(source + "#corrupt", "Backup: AHFigyelo.lua looks truncated / damaged, not copying it")
        return False
    _last_backup_error.pop(source + "#corrupt", None)

    os.makedirs(folder, exist_ok=True)
    items = _backup_list(folder)
    # unchanged? (identical byte for byte to the last copy)
    if items:
        try:
            with open(os.path.join(folder, items[-1][1]), "rb") as f:
                if f.read() == data:
                    return False
        except OSError:
            pass

    # sudden shrinking: first set the earlier big one aside in the PRESERVED folder
    recent = [e for e in items if now - e[0] <= 7 * 86400]
    sizes = []
    for _ts, n in recent:
        try:
            sizes.append(os.path.getsize(os.path.join(folder, n)))
        except OSError:
            pass
    was_big = max(sizes) if sizes else 0
    shrank = was_big >= BACKUP_SHRINK_MIN and len(data) < was_big * BACKUP_SHRINK_RATIO
    if shrank:
        try:
            _backup_preserve(folder, recent)
        except OSError as error:
            log(f"Backup: the PRESERVED copy failed: {error}")

    name = f"AHFigyelo_{datetime.fromtimestamp(now):%Y-%m-%d_%H-%M-%S}.lua"
    target = os.path.join(folder, name)
    tmp = target + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        if os.path.getsize(tmp) != len(data):
            raise OSError("the size of the copy does not match")
        os.replace(tmp, target)
    except OSError as error:
        _backup_error(source + "#write", f"Backup: writing the copy failed ({error})")
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
    _last_backup_error.pop(source + "#write", None)

    size = f"{len(data) / 1_000_000:.1f} MB"
    if shrank:
        log(f"WARNING: AH Ward's save suddenly became much smaller ({was_big / 1_000_000:.1f} MB -> {size}). "
            f"The earlier big backup was also put into backups\\{account}\\{PRESERVED_DIR}.")
    else:
        log(f"AH Ward save copied: backups\\{account}\\{name} ({size})")
    _backup_thin_out(folder, now)
    return True


def backup_round(wow_dir: str, target_root: str = None) -> None:
    """Copies the AHFigyelo.lua save of every account. An error can never stop the collecting."""
    target_root = target_root or BACKUPS
    try:
        for source in backup_sources(wow_dir):
            try:
                backup_one_file(source, target_root)
            except Exception as error:  # noqa: BLE001
                _backup_error(source + "#unexpected", f"Backup: unexpected error ({error})")
    except Exception as error:  # noqa: BLE001
        _backup_error("#glob", f"Backup: unexpected error ({error})")


# ---------------------------------------------------------------------------
# Settings (asked on first start)
# ---------------------------------------------------------------------------
def goldscout_houses(wow_dir: str):
    """Reads from the GoldScout Companion file which houses you use."""
    path = os.path.join(wow_dir, "Interface", "AddOns", "GoldScout_Prices", "Prices.lua")
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read(2_000_000)
    except OSError:
        return {}
    found = {}
    for key, house in re.findall(r'\["([^"]*)"\]\s*=\s*\{[^{]*?house\s*=\s*(\d+)', text):
        found[int(house)] = key.rsplit("-", 1)[-1]
    return found


def ask_settings() -> dict:
    print("\n=== AH Collector - first setup ===\n")
    print("1) You need a Blizzard API key (free):")
    print("   - Open https://develop.battle.net/access/clients and log in with your Battle.net account.")
    print("   - Create Client: any name (e.g. ah-collector), the Redirect URL can stay empty,")
    print("     'Service URL' is not needed. After saving, copy the Client ID and the Client Secret.\n")
    client_id = input("Client ID: ").strip()
    client_secret = input("Client Secret: ").strip()
    region = input("Region (eu / us) [eu]: ").strip().lower() or "eu"

    wow = input(f"WoW Forever folder [{DEFAULT_WOW_DIR}]: ").strip() or DEFAULT_WOW_DIR
    if not os.path.isdir(os.path.join(wow, "Interface", "AddOns")):
        print(f"Warning: cannot find the Interface\\AddOns folder in: {wow}")

    api = Blizzard(client_id, client_secret, region)
    try:
        everything = api.houses()
    except Exception as error:  # noqa: BLE001 - every error has to be shown here
        print(f"\nCould not connect to the Blizzard API: {error}")
        print("Check the Client ID and the Secret, then start again.")
        sys.exit(1)

    gs = goldscout_houses(wow)
    print("\nAuction houses of the region:")
    for house_id, name, faction in everything:
        mark = "  <- yours according to GoldScout" if house_id in gs else ""
        print(f"  {house_id}: {name}{mark}")
    default = ",".join(str(h) for h in sorted(gs)) if gs else ""
    answer = input(f"\nWhich houses should I collect? (comma separated, e.g. 110,117) [{default}]: ").strip() or default
    names = {house_id: faction for house_id, _, faction in everything}
    houses = {}
    for part in answer.split(","):
        if part.strip().isdigit():
            house_id = int(part)
            houses[str(house_id)] = names.get(house_id, gs.get(house_id, "Neutral"))
    if not houses:
        print("You did not give any house, exiting.")
        sys.exit(1)

    settings = {"client_id": client_id, "client_secret": client_secret, "region": region,
                "wow_dir": wow, "houses": houses}
    write_json(SETTINGS, settings)
    print(f"\nSaved: {SETTINGS}")
    print("Never give the Client Secret to anyone (this file stays on your computer only).\n")
    return settings


# ---------------------------------------------------------------------------
# Main program
# ---------------------------------------------------------------------------
def one_round(api: Blizzard, settings: dict) -> None:
    state = read_json(STATE, {})
    houses = {int(k): v for k, v in settings["houses"].items()}
    new_data = False
    for house_id, faction in sorted(houses.items()):
        try:
            result = download_house(api, house_id, state)
        except Exception as error:  # noqa: BLE001 - one house failing must not stop the others
            log(f"Error at house {house_id} ({faction}): {error}")
            continue
        if result is None:
            continue
        t, items = result
        save_snapshot(house_id, t, items)
        new_data = True
        log(f"{house_id} ({faction}): new data ({datetime.fromtimestamp(t):%m.%d. %H:%M}), {len(items)} items")
    write_json(STATE, state)
    if new_data:
        write_addon(settings["wow_dir"], houses)
        log("AHFigyelo_Data updated - visible in game after /reload.")


def load_settings():
    settings = read_json(SETTINGS, None)
    if settings:
        # settings files of the earlier (Hungarian) version
        for old, new in (("regio", "region"), ("wow_mappa", "wow_dir"), ("hazak", "houses"), ("felho_url", "cloud_url")):
            if old in settings and new not in settings:
                settings[new] = settings.pop(old)
    return settings


def main() -> None:
    migrate_old_names()
    if "--cloud" in sys.argv:      # called by GitHub Actions, settings come from the secrets
        cloud_round()
        return
    if "--cloud-url" in sys.argv:  # on the PC: save the address of the cloud data, then download once
        i = sys.argv.index("--cloud-url")
        if i + 1 >= len(sys.argv):
            print("Usage: python ah_collector.py --cloud-url https://raw.githubusercontent.com/<user>/<repo>/data/Data.lua")
            return
        settings = load_settings()
        if not settings:
            print("Run the first start once before (it asks for the WoW folder).")
            return
        settings["cloud_url"] = sys.argv[i + 1].strip()
        write_json(SETTINGS, settings)
        print("Saved. Downloading...")
        print("Done, new data." if cloud_download(settings) else "No new data, or an error happened (see collector.log).")
        return
    if "--cloud-off" in sys.argv:  # switch back to collecting on this PC
        settings = load_settings() or {}
        settings.pop("cloud_url", None)
        write_json(SETTINGS, settings)
        print("Switched off: from now on this PC collects.")
        return
    settings = load_settings() or ask_settings()
    if settings is not None:
        write_json(SETTINGS, settings)   # also saves the renamed keys of an older settings file
    api = Blizzard(settings["client_id"], settings["client_secret"], settings.get("region", "eu"))

    if "--houses" in sys.argv:
        for house_id, name, faction in api.houses():
            print(f"{house_id}: {name} ({faction})")
        return
    if "--backup" in sys.argv:
        if not backup_sources(settings["wow_dir"]):
            print("Cannot find the AHFigyelo.lua save in: "
                  + os.path.join(settings["wow_dir"], "WTF", "Account", "*", "SavedVariables"))
        backup_round(settings["wow_dir"])
        return
    if "--once" in sys.argv:
        if settings.get("cloud_url"):
            cloud_download(settings)
        else:
            one_round(api, settings)
        backup_round(settings["wow_dir"])
        return

    log(f"AH Collector started: {', '.join(f'{h} ({f})' for h, f in settings['houses'].items())}, "
        f"checking every {CHECK_MINUTES} minutes. Stop: Ctrl+C or close the window.")
    while True:
        try:
            if settings.get("cloud_url"):
                cloud_download(settings)   # the cloud collects, we only download
            else:
                one_round(api, settings)
        except Exception as error:  # noqa: BLE001 - a background program must not stop because of one error
            log(f"Error: {error}")
        backup_round(settings["wow_dir"])   # has its own error handling, cannot stop the collecting
        time.sleep(CHECK_MINUTES * 60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped.")
