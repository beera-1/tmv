import os
import re
import html
import asyncio
import logging
import threading
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse, unquote

import cloudscraper
from pyrogram import Client
from motor.motor_asyncio import AsyncIOMotorClient

from configs import *


# ============================================================
# PREPARE ENVIRONMENT
# ============================================================

os.makedirs("downloads", exist_ok=True)
logging.basicConfig(level=logging.INFO)

scraper = cloudscraper.create_scraper(delay=10, browser="chrome")
_scraper_lock = threading.Lock()
THUMB_PATH = os.path.join(os.path.dirname(__file__), "thumb.jpg")

DOWNLOAD_LOCK = asyncio.Lock()


# ============================================================
# USER CLIENT
# IMPORTANT: utilities.py imports this same User instance.
# ============================================================

User = Client(
    "User",
    session_string=USER_SESSION_STRING,
    api_id=API_ID,
    api_hash=API_HASH
)


# ============================================================
# DOWNLOAD FILE
# ============================================================

def _download_sync(url: str, local_filename: str) -> bool:
    response = None
    try:
        with _scraper_lock:
            response = scraper.get(url, stream=True, timeout=60)
            response.raise_for_status()

            with open(local_filename, "wb") as file:
                for chunk in response.iter_content(chunk_size=1024 * 64):
                    if chunk:
                        file.write(chunk)

        return (
            os.path.exists(local_filename)
            and os.path.getsize(local_filename) > 0
        )

    except Exception as error:
        logging.error("Download error for %s: %s", url, error)
        return False

    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass


async def download_file(url: str, local_filename: str) -> bool:
    for attempt in range(1, 4):
        if os.path.exists(local_filename):
            try:
                os.remove(local_filename)
            except OSError:
                pass

        success = await asyncio.to_thread(
            _download_sync,
            url,
            local_filename
        )

        if success:
            logging.info("Downloaded successfully: %s", local_filename)
            return True

        logging.warning(
            "Download failed (%s/3): %s",
            attempt,
            url
        )

        await asyncio.sleep(2)

    if os.path.exists(local_filename):
        try:
            os.remove(local_filename)
        except OSError:
            pass

    return False


# ============================================================
# CLEAN TORRENT NAME
# ============================================================

def clean_filename(name: str) -> str:
    if not name:
        name = "Unknown"

    name = unquote(str(name).strip())

    name = re.sub(
        r"^\s*(?:www\.)?[a-zA-Z0-9-]+\."
        r"(?:com|net|org|in|co|cc|me|tv|to|io|site|online|xyz)"
        r"(?:\s*[-_:]\s*|\s+)",
        "",
        name,
        flags=re.IGNORECASE
    )

    name = re.sub(
        r"^\s*(\S*TamilMV\S*[\s-]*)+",
        "",
        name,
        flags=re.IGNORECASE
    )

    name = re.sub(r'[\\/*?:"<>|]', "_", name)
    name = re.sub(r"^[\s\-_]+", "", name).strip()

    if not name:
        name = "Unknown"

    if not name.lower().endswith(".torrent"):
        name += ".torrent"

    prefix = "@AddaFileZ"

    if not name.lower().startswith(prefix.lower()):
        name = f"{prefix} - {name}"

    return name


async def _send_document_with_name(chat_id, document_path, file_name, thumb, caption):
    try:
        return await User.send_document(
            chat_id=chat_id,
            document=document_path,
            file_name=file_name,
            thumb=thumb,
            caption=caption
        )
    except TypeError:
        # Fallback for Pyrogram/fork builds that do not accept file_name on send_document
        return await User.send_document(
            chat_id=chat_id,
            document=document_path,
            thumb=thumb,
            caption=caption
        )


# ============================================================
# SEND NEW LINK NOTIFICATION
# Returns True only when the group upload and leech command
# succeed. Failed notifications remain pending in MongoDB.
# ============================================================

async def send_new_link_notification(link):
    if not link or not link.get("link"):
        return False

    if not User.is_connected:
        await User.start()

    filename = clean_filename(link.get("name", "file"))
    category = link.get("category", "Movies")

    # Unique local filename avoids collisions on disk without leaking UUID to Telegram.
    local_filename = os.path.join(
        "downloads",
        f"{uuid.uuid4().hex}_{filename}"
    )

    async with DOWNLOAD_LOCK:
        try:
            logging.info("Processing attachment: %s", filename)

            downloaded = await download_file(
                link["link"],
                local_filename
            )

            if not downloaded:
                logging.error("Could not download: %s", filename)
                return False

            safe_filename = html.escape(filename)
            safe_category = html.escape(str(category))
            caption = (
                f"<b>{safe_filename}\n\n"
                f"#{safe_category} #1TMV\n\n"
                f"Powered By ✨ @AddaFileZ</b>"
            )

            thumb = THUMB_PATH if os.path.exists(THUMB_PATH) else None

            # Upload to main group.
            sent_msg = await _send_document_with_name(
                chat_id=GROUP_ID,
                document_path=local_filename,
                file_name=filename,
                thumb=thumb,
                caption=caption
            )

            if not sent_msg:
                return False

            # Trigger leech command.
            await User.send_message(
                chat_id=GROUP_ID,
                text="/qbleech1",
                reply_to_message_id=sent_msg.id
            )

            # Optional RSS channel.
            rss_chat = globals().get("RSS_CHAT")
            if rss_chat:
                try:
                    await _send_document_with_name(
                        chat_id=rss_chat,
                        document_path=local_filename,
                        file_name=filename,
                        thumb=thumb,
                        caption=caption
                    )
                except Exception as error:
                    logging.error(
                        "RSS upload failed for %s: %s",
                        filename,
                        error,
                        exc_info=True
                    )

            logging.info("Successfully sent: %s", filename)
            return True

        except Exception as error:
            logging.error(
                "Notification failed for %s: %s",
                filename,
                error,
                exc_info=True
            )
            return False

        finally:
            if os.path.exists(local_filename):
                try:
                    os.remove(local_filename)
                except OSError as error:
                    logging.warning(
                        "Could not remove %s: %s",
                        local_filename,
                        error
                    )


# ============================================================
# DATABASE
# ============================================================

class Database:

    def __init__(self, url, db_name):
        self.client = AsyncIOMotorClient(
            url,
            serverSelectionTimeoutMS=20000,
            connectTimeoutMS=20000
        )

        self.db = self.client[db_name]

        self.users_coll = self.db.users
        self.links_coll = self.db.attachments
        self.topics_coll = self.db.processed_topics

        self._indexes_ready = False
        self._index_lock = asyncio.Lock()

    # --------------------------------------------------------
    # INDEXES
    # --------------------------------------------------------

    async def ensure_indexes(self):
        if self._indexes_ready:
            return

        async with self._index_lock:
            if self._indexes_ready:
                return

            try:
                await self.links_coll.create_index(
                    "link",
                    unique=True,
                    name="unique_attachment_link"
                )
            except Exception as error:
                logging.warning(
                    "Attachment index could not be created: %s",
                    error
                )

            try:
                await self.topics_coll.create_index(
                    "topic_id",
                    unique=True,
                    name="unique_processed_topic"
                )
            except Exception as error:
                logging.warning(
                    "Topic index could not be created: %s",
                    error
                )

            self._indexes_ready = True

    # --------------------------------------------------------
    # USERS
    # --------------------------------------------------------

    async def add_user(self, user_id):
        user_id = int(user_id)

        await self.users_coll.update_one(
            {"id": user_id},
            {"$setOnInsert": {"id": user_id}},
            upsert=True
        )

    async def is_present(self, user_id):
        return bool(
            await self.users_coll.find_one(
                {"id": int(user_id)}
            )
        )

    async def total_users(self):
        return await self.users_coll.count_documents({})

    # --------------------------------------------------------
    # ATTACHMENT DATABASE
    # --------------------------------------------------------

    async def count_all_links(self):
        return await self.links_coll.count_documents({})

    async def search_movie(self, movie_name):
        regex_query = {
            "name": {
                "$regex": re.escape(movie_name).replace(
                    r"\ ",
                    r".*"
                ),
                "$options": "i"
            }
        }

        return await self.links_coll.find(
            regex_query
        ).to_list(length=None)

    async def get_last_documents(self, count):
        return await self.links_coll.find(
            {}
        ).sort(
            "added_on", -1
        ).limit(
            count
        ).to_list(count)

    # --------------------------------------------------------
    # TOPIC TRACKING
    # --------------------------------------------------------

    async def is_topic_processed(self, topic_id):
        await self.ensure_indexes()

        if not topic_id:
            return False

        return bool(
            await self.topics_coll.find_one(
                {"topic_id": str(topic_id)}
            )
        )

    async def mark_topic_processed(self, topic_id, page_url):
        await self.ensure_indexes()

        if not topic_id:
            return

        await self.topics_coll.update_one(
            {"topic_id": str(topic_id)},
            {
                "$set": {
                    "topic_id": str(topic_id),
                    "page_url": page_url,
                    "processed_at": datetime.now(timezone.utc)
                }
            },
            upsert=True
        )

        logging.info("Topic marked processed: %s", topic_id)

    # --------------------------------------------------------
    # ADD DOCUMENTS
    # --------------------------------------------------------

    async def add_document(self, document):
        await self.ensure_indexes()

        img_url = document.get("img_url")
        page_url = document.get("page_url")
        topic_id = document.get("topic_id")

        links = document.get("links", [])

        if not links:
            return 0

        inserted_count = 0

        for link in links:
            original_url = link.get("link")

            if not original_url:
                continue

            parsed = urlparse(original_url)

            link_path = parsed.path

            if parsed.query:
                link_path += f"?{parsed.query}"

            new_doc = {
                "img_url": img_url,
                "name": link.get("name", "Unknown"),
                "link": link_path,
                "original_url": original_url,
                "category": link.get("category", "Movies"),
                "added_on": datetime.now(timezone.utc),
                "page_url": page_url,
                "topic_id": str(topic_id) if topic_id else None,
                "notification_sent": False
            }

            try:
                result = await self.links_coll.update_one(
                    {"link": link_path},
                    {"$setOnInsert": new_doc},
                    upsert=True
                )

                if result.upserted_id:
                    inserted_count += 1

                    logging.info(
                        "[DB] New attachment inserted: %s",
                        new_doc["name"]
                    )

            except Exception as error:
                logging.error(
                    "[DB] Attachment insert error: %s",
                    error,
                    exc_info=True
                )

        await self.retry_pending_notifications()

        if topic_id:
            await self.mark_topic_processed(
                topic_id,
                page_url
            )

        return inserted_count

    # --------------------------------------------------------
    # RETRY FAILED TELEGRAM NOTIFICATIONS
    # --------------------------------------------------------

    async def retry_pending_notifications(self, limit=10):
        pending = self.links_coll.find(
            {
                "notification_sent": False,
                "original_url": {"$exists": True}
            }
        ).sort(
            "added_on", 1
        ).limit(limit)

        async for item in pending:
            link = {
                "name": item.get("name", "file"),
                "link": item.get("original_url"),
                "category": item.get("category", "Movies")
            }

            success = await send_new_link_notification(link)

            if success:
                await self.links_coll.update_one(
                    {"_id": item["_id"]},
                    {
                        "$set": {
                            "notification_sent": True,
                            "notification_sent_at": datetime.now(timezone.utc)
                        }
                    }
                )
            else:
                logging.warning(
                    "Notification still pending: %s",
                    item.get("name")
                )


# ============================================================
# GLOBAL DATABASE INSTANCE
# ============================================================

db = Database(
    DATABASE_URL,
    "MadxBotz_Scrapper"
)
