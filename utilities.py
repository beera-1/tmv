
import asyncio
import logging
import re
import traceback
from datetime import datetime
from urllib.parse import urljoin

import aiohttp
from aiohttp import web
from bs4 import BeautifulSoup
import cloudscraper

from configs import *
from database import db, User


# ============================================================
# GLOBALS & CONSTANTS
# ============================================================

scraper = cloudscraper.create_scraper(
    delay=10,
    browser="chrome"
)

PROCESS_LOCK = asyncio.Lock()

# Matches valid 5+ digit topic IDs.
# Supports normal IPS topic URLs and trailing slashes.
TOPIC_REGEX = re.compile(
    r"/index\.php\?/forums/topic/([1-9]\d{4,})-([a-z0-9][a-z0-9-]*)",
    re.IGNORECASE
)


# ============================================================
# URL UTILITIES
# ============================================================

def fix_url(href: str) -> str:
    if not href:
        return ""

    href = href.strip()

    if href.startswith("//"):
        return "https:" + href

    if href.startswith("http://") or href.startswith("https://"):
        return href

    return urljoin(BASE_URL, href)


def get_topic_id(url: str):
    if not url:
        return None

    match = TOPIC_REGEX.search(url)

    if match:
        return match.group(1)

    return None


# ============================================================
# CATEGORIZATION
# ============================================================

def categorize_content(title: str) -> str:
    t = title.lower()

    series_patterns = [
        r"s\d{1,2}",
        r"ep\s?\d+",
        r"episode",
        r"season",
        r"complete"
    ]

    if (
        any(re.search(pattern, t) for pattern in series_patterns)
        or "web series" in t
        or "tv show" in t
    ):
        return "Series"

    if "dubbed" in t or "tam+" in t or "multi" in t:
        return "Dubbed"

    return "Movies"


def get_size_in_bytes(text):
    if not text:
        return None

    text = str(text).lower()

    match = re.search(
        r"(\d+(?:\.\d+)?)\s*(gb|mb)",
        text
    )

    if not match:
        return None

    value = float(match.group(1))
    unit = match.group(2)

    if unit == "gb":
        return int(value * 1024 * 1024 * 1024)

    return int(value * 1024 * 1024)


# ============================================================
# FETCH PAGE
# ============================================================

async def fetch(url):
    try:
        response = await asyncio.to_thread(
            scraper.get,
            url,
            timeout=30
        )

        if response.status_code == 404:
            logging.warning("Page not found (404): %s", url)
            return None

        response.raise_for_status()
        return response.text

    except Exception as error:
        logging.error(
            "Error fetching %s: %s",
            url,
            error,
            exc_info=True
        )
        return None


# ============================================================
# PARSE TOPIC LINKS
# ============================================================

async def parse_links(html):
    soup = BeautifulSoup(html, "html.parser")

    links = []
    seen_topic_ids = set()

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()

        match = TOPIC_REGEX.search(href)

        if not match:
            continue

        topic_id = match.group(1)

        # Prevent duplicate topic links on the same page.
        if topic_id in seen_topic_ids:
            continue

        seen_topic_ids.add(topic_id)

        # Keep the topic URL clean.
        clean_href = href.split("&", 1)[0].rstrip("/")

        full_url = fix_url(clean_href)

        if full_url:
            links.append(full_url)

    logging.info(
        "Found %s valid unique topic links.",
        len(links)
    )

    return links


# ============================================================
# FETCH ATTACHMENTS
# ============================================================

async def fetch_attachments(page_url):
    html = await fetch(page_url)

    if not html:
        return None

    topic_id = get_topic_id(page_url)

    if not topic_id:
        logging.warning(
            "Could not identify topic ID: %s",
            page_url
        )
        return None

    # Persistent duplicate-topic protection.
    if await db.is_topic_processed(topic_id):
        logging.info(
            "Skipping already processed topic: %s",
            topic_id
        )
        return None

    episode_pattern = re.compile(
        r"E(?:P)?(\d{1,2})",
        re.IGNORECASE
    )

    non_episode_regex = re.compile(
        r"S(\d{1,2})\s*(?:E|EP)?\s*\(?(\d+(?:-\d+)?)\)?",
        re.IGNORECASE
    )

    tamilmv_domain_regex = re.compile(
        r"www\.1TamilMV\.[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*",
        re.IGNORECASE
    )

    soup = BeautifulSoup(html, "html.parser")

    all_qualities = []

    content_div = soup.find(
        "div",
        class_="cPost_contentWrap"
    )

    img_url = None

    if content_div:
        img_tag = content_div.find("img")

        if img_tag and img_tag.get("src"):
            img_url = fix_url(img_tag.get("src"))

    highest_episode_number = 0
    highest_episode_links = []

    season_based_links = []
    highest_season = 0
    highest_episode_range = (0, 0)

    search_scope = content_div if content_div else soup

    for anchor in search_scope.find_all("a", href=True):
        href = anchor["href"]

        if "attachment.php" not in href.lower():
            continue

        link_text = anchor.get_text(
            " ",
            strip=True
        )

        if not link_text:
            continue

        size_in_bytes = None

        # Find attachment size in nearby text.
        for sibling in anchor.find_all_next(
            string=True,
            limit=8
        ):
            if re.search(
                r"\d+(?:\.\d+)?\s*(?:GB|MB)",
                str(sibling),
                re.IGNORECASE
            ):
                size_in_bytes = get_size_in_bytes(sibling)
                break

        if not size_in_bytes:
            size_in_bytes = get_size_in_bytes(link_text)

        clean_link_text = tamilmv_domain_regex.sub(
            "",
            link_text,
            count=1
        )

        clean_link_text = re.sub(
            r"\s*-\s*-\s*",
            " - ",
            clean_link_text,
            count=1
        ).strip()

        clean_link_text = re.sub(
            r"^[\s\-_]+",
            "",
            clean_link_text
        ).strip()

        item = {
            "name": clean_link_text,
            "link": fix_url(href),
            "size_bytes": size_in_bytes,
            "category": categorize_content(clean_link_text)
        }

        # ----------------------------------------------------
        # TV SHOW SEASON BATCH
        # ----------------------------------------------------

        season_match = non_episode_regex.search(link_text)

        if season_match:
            season_number = int(season_match.group(1))
            episode_range = season_match.group(2)

            if "-" in episode_range:
                episode_start, episode_end = map(
                    int,
                    episode_range.split("-")
                )
            else:
                episode_start = episode_end = int(episode_range)

            if (
                season_number > highest_season
                or (
                    season_number == highest_season
                    and episode_end > highest_episode_range[1]
                )
            ):
                highest_season = season_number
                highest_episode_range = (
                    episode_start,
                    episode_end
                )
                season_based_links = [item]

            elif (
                season_number == highest_season
                and episode_start <= highest_episode_range[1]
            ):
                season_based_links.append(item)

            continue

        # ----------------------------------------------------
        # TV SHOW SINGLE EPISODE
        # ----------------------------------------------------

        episode_matches = episode_pattern.findall(link_text)

        if episode_matches:
            current_episode_number = max(
                int(ep) for ep in episode_matches
            )

            if current_episode_number > highest_episode_number:
                highest_episode_number = current_episode_number
                highest_episode_links = [item]

            elif current_episode_number == highest_episode_number:
                highest_episode_links.append(item)

            continue

        # ----------------------------------------------------
        # MOVIE / OTHER QUALITIES
        # ----------------------------------------------------

        all_qualities.append(item)

    # --------------------------------------------------------
    # SELECT FINAL ATTACHMENTS
    # --------------------------------------------------------

    if season_based_links:
        final_links = season_based_links

    elif highest_episode_links:
        final_links = highest_episode_links

    else:
        final_links = all_qualities

    if not final_links:
        logging.info(
            "No attachments found in topic: %s",
            page_url
        )
        return None

    # Remove duplicate attachment URLs inside this topic.
    unique_links = []
    seen_links = set()

    for item in final_links:
        link_url = item.get("link")

        if not link_url or link_url in seen_links:
            continue

        seen_links.add(link_url)
        unique_links.append(item)

    if not unique_links:
        return None

    document = {
        "topic_id": topic_id,
        "page_url": page_url,
        "img_url": img_url,
        "links": unique_links,
        "added_on": datetime.utcnow()
    }

    await db.add_document(document)

    logging.info(
        "Finished processing topic %s (%s attachments).",
        topic_id,
        len(unique_links)
    )

    return document


# ============================================================
# MAIN PROCESSING LOOP
# ============================================================

async def start_processing():
    # Prevent overlapping scraping cycles.
    if PROCESS_LOCK.locked():
        logging.warning(
            "Previous scraping cycle is still running. Skipping."
        )
        return

    async with PROCESS_LOCK:
        logging.info("Starting scraper cycle...")

        # Retry failed Telegram notifications.
        try:
            await db.retry_pending_notifications()
        except Exception as error:
            logging.error(
                "Pending notification retry failed: %s",
                error,
                exc_info=True
            )

        main_page_html = await fetch(BASE_URL)

        if not main_page_html:
            logging.warning(
                "No content found on the main page!"
            )
            return

        fetched_links = await parse_links(main_page_html)

        if not fetched_links:
            logging.warning(
                "No valid topic links found."
            )
            return

        processed_count = 0
        skipped_count = 0

        for topic_url in fetched_links:
            topic_id = get_topic_id(topic_url)

            if not topic_id:
                continue

            try:
                if await db.is_topic_processed(topic_id):
                    skipped_count += 1

                    logging.info(
                        "Already processed; skipping topic %s",
                        topic_id
                    )
                    continue

                logging.info(
                    "Fetching topic %s: %s",
                    topic_id,
                    topic_url
                )

                result = await fetch_attachments(topic_url)

                if result:
                    processed_count += 1

            except Exception as error:
                logging.error(
                    "Error processing topic %s: %s",
                    topic_url,
                    error,
                    exc_info=True
                )

            await asyncio.sleep(2)

        logging.info(
            "Scraper cycle completed. Processed: %s | Skipped: %s",
            processed_count,
            skipped_count
        )


# ============================================================
# WEB SERVER
# ============================================================

routes = web.RouteTableDef()


@routes.get("/", allow_head=True)
async def root_route_handler(request):
    return web.json_response("MadxBotz")


async def web_server():
    web_app = web.Application(
        client_max_size=30000000
    )

    web_app.add_routes(routes)

    return web_app


# ============================================================
# BACKGROUND SCRAPER
# ============================================================

async def ping_server():
    while True:
        try:
            await start_processing()

        except Exception as error:
            logging.error(
                "Unexpected scraper error: %s",
                error,
                exc_info=True
            )

        await asyncio.sleep(60)


# ============================================================
# USER SESSION & MAIN SERVER PING
# ============================================================

async def ping_main_server():
    try:
        if not User.is_connected:
            await User.start()

        logging.info("User Session started.")

        await User.send_message(
            GROUP_ID,
            "User Session Started"
        )

    except Exception as error:
        logging.error(
            "Error Starting User: %s",
            error,
            exc_info=True
        )

    while True:
        await asyncio.sleep(250)

        try:
            timeout = aiohttp.ClientTimeout(total=10)

            async with aiohttp.ClientSession(
                timeout=timeout
            ) as session:

                async with session.get(SERVER_URL) as response:
                    logging.info(
                        "Pinged server with response: %s",
                        response.status
                    )

        except (asyncio.TimeoutError, TimeoutError):
            logging.warning(
                "Couldn't connect to the site URL."
            )

        except Exception:
            traceback.print_exc()


# ============================================================
# STOP USER SESSION
# ============================================================

async def stop_user():
    try:
        if User.is_connected:
            await User.send_message(
                GROUP_ID,
                "User Session Stopped"
            )

            await User.stop()

            logging.info("User Session Stopped")

    except Exception as error:
        logging.error(
            "Error stopping User: %s",
            error,
            exc_info=True
        )
