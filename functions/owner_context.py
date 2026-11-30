# By @aliyhacker
# owner_context version 4
import asyncio
import json
import os
import re
import time

from google.genai import types
from telethon import events, functions
from telethon.tl.types import (
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    InputPeerSelf,
    InputUserSelf,
    PeerChannel,
)

OWNER_CONTEXT_TTL = 300
AUTO_REFRESH_DEBOUNCE = 4.0
CHANNEL_POST_LIMIT = 15
MAX_POST_CHARS = 700
MAX_PROFILE_PHOTOS = 3
MAX_SAVED_MUSIC = 20
MAX_GIFTS = 25
PHOTO_CACHE_FILE = "owner_photo_cache.json"
PHOTO_VISION_TIMEOUT = 15.0

GIFT_EMOJI_NAMES = {
    "💝": "Heart",
    "❤️": "Heart",
    "🧸": "Teddy Bear",
    "🎁": "Gift Box",
    "🌹": "Rose",
    "🎂": "Birthday Cake",
    "💐": "Bouquet",
    "🚀": "Rocket",
    "🏆": "Trophy",
    "💍": "Ring",
    "💎": "Diamond",
    "🍾": "Champagne",
    "🍭": "Lollipop",
    "🐰": "Bunny",
    "⭐": "Star",
    "🎄": "Christmas Tree",
    "🎅": "Santa",
    "⛄": "Snowman",
    "🎃": "Pumpkin",
    "👑": "Crown",
}

owner_context_lock = asyncio.Lock()
owner_refresh_task = None
owner_debounce_task = None
owner_auto_refresh_registered = False
owner_context_cache = {
    "text": "",
    "updated_at": 0.0,
    "owner_id": None,
    "channel_id": None,
}


def load_photo_cache(path=PHOTO_CACHE_FILE):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_photo_cache(cache, path=PHOTO_CACHE_FILE):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ Photo cache save error: {e}")


def format_duration(seconds):
    try:
        total = int(seconds or 0)
        mins, secs = divmod(total, 60)
        return f"{mins}:{secs:02d}"
    except Exception:
        return ""


def extract_sticker_emoji(doc):
    if not doc:
        return ""
    for attr in getattr(doc, "attributes", []) or []:
        if isinstance(attr, DocumentAttributeSticker):
            return (getattr(attr, "alt", None) or "").strip()
    return ""


def format_music_doc(doc):
    if not doc:
        return None
    title = ""
    performer = ""
    duration = 0
    filename = ""
    for attr in getattr(doc, "attributes", []) or []:
        if isinstance(attr, DocumentAttributeAudio):
            title = (getattr(attr, "title", None) or "").strip()
            performer = (getattr(attr, "performer", None) or "").strip()
            duration = getattr(attr, "duration", 0) or 0
        elif isinstance(attr, DocumentAttributeFilename):
            filename = (getattr(attr, "file_name", None) or "").strip()

    if title and performer:
        label = f"{title} — {performer}"
    elif title:
        label = title
    elif filename:
        label = filename
    else:
        label = f"Audio #{getattr(doc, 'id', 'unknown')}"

    dur_str = format_duration(duration)
    return f"{label} ({dur_str})" if dur_str else label


def format_gift_object(gift, saved=None, action=None):
    if not gift:
        return None

    gift_cls = type(gift).__name__
    is_unique = "Unique" in gift_cls or getattr(gift, "slug", None) is not None

    title = (getattr(gift, "title", None) or "").strip()
    num = getattr(gift, "num", None)
    slug = (getattr(gift, "slug", None) or "").strip()
    stars = getattr(gift, "stars", None)
    upgrade_stars = getattr(gift, "upgrade_stars", None)
    resell_stars = getattr(gift, "resell_stars", None)
    limited = getattr(gift, "limited", False)
    avail_remains = getattr(gift, "availability_remains", None)
    avail_total = getattr(gift, "availability_total", None)

    sticker_doc = getattr(gift, "sticker", None)
    emoji = extract_sticker_emoji(sticker_doc)
    emoji_name = GIFT_EMOJI_NAMES.get(emoji, "") if emoji else ""

    attr_details = []
    for attr in getattr(gift, "attributes", []) or []:
        attr_cls = type(attr).__name__
        attr_name = (getattr(attr, "name", None) or "").strip()
        if not attr_name:
            continue
        rarity = getattr(attr, "rarity_permille", None)
        rarity_str = f" {rarity / 10:.1f}%" if isinstance(rarity, (int, float)) and rarity > 0 else ""
        if "Model" in attr_cls:
            attr_details.append(f"model: {attr_name}{rarity_str}")
        elif "Backdrop" in attr_cls:
            attr_details.append(f"backdrop: {attr_name}{rarity_str}")
        elif "Pattern" in attr_cls:
            attr_details.append(f"symbol: {attr_name}{rarity_str}")

    if title and num is not None:
        desc = f"{title} #{num}"
    elif title:
        desc = title
    elif emoji and emoji_name:
        desc = f"{emoji} {emoji_name}"
    elif emoji:
        desc = f"{emoji} Gift"
    elif slug:
        desc = slug
    elif stars is not None:
        desc = f"Telegram Gift ({stars} Stars)"
    else:
        desc = f"Gift #{getattr(gift, 'id', 'unknown')}"

    if attr_details:
        desc = f"{desc} [{', '.join(attr_details)}]"

    tags = []
    if is_unique:
        tags.append("collectible/upgraded")
    if stars is not None and f"{stars} Stars" not in desc:
        tags.append(f"{stars} Stars")
    if limited:
        if avail_total is not None and avail_remains is not None:
            tags.append(f"limited {avail_remains}/{avail_total}")
        elif avail_total is not None:
            tags.append(f"limited of {avail_total}")
        else:
            tags.append("limited")

    can_upgrade = bool(
        (saved and getattr(saved, "can_upgrade", False))
        or (action and getattr(action, "can_upgrade", False))
        or (not is_unique and upgrade_stars is not None)
    )
    prepaid_upgrade = bool(
        (saved and getattr(saved, "prepaid_upgrade_hash", None))
        or (action and getattr(action, "upgrade_stars", None))
    )
    if not is_unique:
        if prepaid_upgrade:
            tags.append("upgradable, upgrade prepaid")
        elif can_upgrade:
            if upgrade_stars:
                tags.append(f"upgradable for {upgrade_stars} Stars")
            else:
                tags.append("upgradable")

    if resell_stars:
        tags.append(f"on sale: {resell_stars} Stars")
    if saved:
        if getattr(saved, "pinned_to_top", False):
            tags.append("pinned")
        if getattr(saved, "unsaved", False):
            tags.append("hidden")
    if action:
        if getattr(action, "transferred", False):
            tags.append("transferred")
        elif getattr(action, "upgrade", False):
            tags.append("upgraded")
        if getattr(action, "name_hidden", False):
            tags.append("anonymous")

    if tags:
        desc = f"{desc} ({', '.join(tags)})"

    msg_obj = None
    if saved and getattr(saved, "message", None):
        msg_obj = saved.message
    elif action and getattr(action, "message", None):
        msg_obj = action.message

    msg_text = (getattr(msg_obj, "text", None) if msg_obj else None) or ""
    msg_text = re.sub(r"\s+", " ", msg_text).strip()
    if msg_text:
        if len(msg_text) > 120:
            msg_text = msg_text[:120] + "..."
        desc = f'{desc} — note: "{msg_text}"'

    return desc


def format_stars_rating_lines(full_user, include_pending=False):
    lines = []
    if not full_user:
        return lines

    sr = getattr(full_user, "stars_rating", None)
    if sr:
        level = getattr(sr, "level", None)
        stars = getattr(sr, "stars", None)
        if stars is None:
            stars = getattr(sr, "rating", None)
        current_lvl_stars = getattr(sr, "current_level_stars", None)
        next_lvl_stars = getattr(sr, "next_level_stars", None)

        parts = []
        if level is not None:
            parts.append(f"Level {level}")
        if stars is not None and next_lvl_stars is not None:
            parts.append(f"{stars} / {next_lvl_stars} stars")
        elif stars is not None:
            parts.append(f"{stars} stars")
        if current_lvl_stars is not None:
            parts.append(f"current level threshold: {current_lvl_stars}")

        if parts:
            lines.append(f"Telegram Stars rating: {', '.join(parts)}")

    if include_pending:
        pending = getattr(full_user, "stars_my_pending_rating", None)
        if pending:
            p_level = getattr(pending, "level", None)
            p_stars = getattr(pending, "stars", None)
            if p_stars is None:
                p_stars = getattr(pending, "rating", None)
            if p_level is not None or p_stars is not None:
                lines.append(f"Pending Stars rating: Level {p_level}, {p_stars} stars")

    return lines


async def describe_profile_photo(genai_client, models, image_bytes):
    if not genai_client or not models or not image_bytes:
        return None
    contents = [
        types.Content(
            role="user",
            parts=[
                types.Part.from_text(
                    text="Describe this Telegram profile photo concisely in 1-2 sentences in English (main subject, setting, mood, and any visible text)."
                ),
                types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
            ],
        )
    ]
    config = types.GenerateContentConfig(
        temperature=0.3,
        max_output_tokens=150,
    )
    for model_name in models:
        try:
            response = await asyncio.wait_for(
                genai_client.aio.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                ),
                timeout=PHOTO_VISION_TIMEOUT,
            )
            text = (response.text or "").strip()
            if text:
                return re.sub(r"\s+", " ", text)
        except Exception:
            continue
    return None


async def fetch_saved_music_lines(client, full_user):
    tracks = []
    seen_ids = set()

    get_saved_music_req = getattr(functions.users, "GetSavedMusicRequest", None)
    if get_saved_music_req:
        try:
            res = await client(
                get_saved_music_req(
                    id=InputUserSelf(),
                    offset=0,
                    limit=MAX_SAVED_MUSIC,
                    hash=0,
                )
            )
            for doc in getattr(res, "documents", []) or []:
                doc_id = getattr(doc, "id", None)
                if doc_id in seen_ids:
                    continue
                seen_ids.add(doc_id)
                label = format_music_doc(doc)
                if label:
                    tracks.append(label)
        except Exception as e:
            print(f"⚠️ Saved music fetch error: {e}")

    pinned_doc = getattr(full_user, "saved_music", None) if full_user else None
    if pinned_doc:
        doc_id = getattr(pinned_doc, "id", None)
        if doc_id not in seen_ids:
            label = format_music_doc(pinned_doc)
            if label:
                tracks.insert(0, label)

    if not tracks:
        return ["OWNER PROFILE MUSIC: None"]

    lines = ["", f"OWNER PROFILE MUSIC ({len(tracks)} pinned):"]
    for idx, track in enumerate(tracks, 1):
        prefix = "[Primary] " if idx == 1 else ""
        lines.append(f"- {prefix}{track}")
    return lines


async def fetch_gifts_lines(client, full_user):
    stargifts_count = getattr(full_user, "stargifts_count", None) if full_user else None
    gift_items = []

    get_saved_gifts_req = getattr(functions.payments, "GetSavedStarGiftsRequest", None)
    if get_saved_gifts_req:
        try:
            res = await client(
                get_saved_gifts_req(
                    peer=InputPeerSelf(),
                    offset="",
                    limit=MAX_GIFTS,
                )
            )
            total = getattr(res, "count", None)
            if total is not None:
                stargifts_count = total

            for saved in getattr(res, "gifts", []) or []:
                desc = format_gift_object(getattr(saved, "gift", None), saved=saved)
                if desc:
                    gift_items.append(desc)
        except Exception as e:
            print(f"⚠️ Star gifts fetch error: {e}")

    if not gift_items and not stargifts_count:
        return ["OWNER PROFILE GIFTS: None"]

    count_label = stargifts_count if stargifts_count is not None else len(gift_items)
    lines = ["", f"OWNER PROFILE GIFTS (total: {count_label}):"]
    if gift_items:
        for item in gift_items:
            lines.append(f"- {item}")
    return lines


async def fetch_profile_photos_lines(client, genai_client=None, models=None):
    try:
        photos = await client.get_profile_photos("me", limit=MAX_PROFILE_PHOTOS)
    except Exception as e:
        print(f"⚠️ Profile photos fetch error: {e}")
        return ["OWNER PROFILE PHOTOS: Unavailable"]

    total = getattr(photos, "total", len(photos))
    if not photos:
        return ["OWNER PROFILE PHOTOS: None"]

    photo_cache = load_photo_cache(PHOTO_CACHE_FILE)
    active_ids = set()
    cache_updated = False
    lines = ["", f"OWNER PROFILE PHOTOS (total: {total}, showing latest {len(photos)}):"]

    for idx, photo in enumerate(photos, 1):
        pid = str(getattr(photo, "id", idx))
        active_ids.add(pid)
        date_obj = getattr(photo, "date", None)
        date_str = date_obj.strftime("%Y-%m-%d") if date_obj else "unknown date"
        tag = "Current avatar" if idx == 1 else f"Avatar #{idx}"

        cached_entry = photo_cache.get(pid)
        description = cached_entry.get("description") if isinstance(cached_entry, dict) else None

        if not description and genai_client and models:
            try:
                img_bytes = await client.download_media(photo, file=bytes)
                if img_bytes:
                    description = await describe_profile_photo(genai_client, models, img_bytes)
                    if description:
                        photo_cache[pid] = {
                            "description": description,
                            "date": date_str,
                        }
                        cache_updated = True
            except Exception as e:
                print(f"⚠️ Profile photo analysis error: {e}")

        if description:
            lines.append(f"- {tag} [{date_str}]: {description}")
        else:
            lines.append(f"- {tag} [{date_str}]")

    stale_keys = [k for k in list(photo_cache.keys()) if k not in active_ids]
    if stale_keys:
        for k in stale_keys:
            photo_cache.pop(k, None)
        cache_updated = True

    if cache_updated:
        save_photo_cache(photo_cache, PHOTO_CACHE_FILE)

    return lines


async def fetch_personal_channel_lines(client, personal_channel_id):
    if not personal_channel_id:
        return ["OWNER LINKED PERSONAL CHANNEL: None"]

    try:
        try:
            channel = await client.get_entity(PeerChannel(personal_channel_id))
        except Exception:
            channel = await client.get_entity(personal_channel_id)

        ch_title = getattr(channel, "title", "Unknown")
        ch_username = f"@{channel.username}" if getattr(channel, "username", None) else "Private/None"
        ch_about = "None"

        try:
            full_ch = await client(functions.channels.GetFullChannelRequest(channel))
            if full_ch.full_chat.about:
                ch_about = full_ch.full_chat.about
        except Exception:
            pass

        lines = [
            "",
            "OWNER LINKED PERSONAL CHANNEL:",
            f"Channel title: {ch_title}",
            f"Channel username: {ch_username}",
            f"Channel ID: {personal_channel_id}",
            f"Channel description: {ch_about}",
        ]

        posts = []
        async for msg in client.iter_messages(channel, limit=CHANNEL_POST_LIMIT * 2):
            text = (msg.message or "").strip()
            if not text:
                continue
            text = re.sub(r"\s+", " ", text)
            if len(text) > MAX_POST_CHARS:
                text = text[:MAX_POST_CHARS] + "..."
            date_str = msg.date.strftime("%Y-%m-%d") if msg.date else ""
            posts.append(f"- [{date_str}] {text}")
            if len(posts) >= CHANNEL_POST_LIMIT:
                break

        if posts:
            lines.append(f"RECENT CHANNEL POSTS (latest {len(posts)}):")
            lines.extend(posts)
        else:
            lines.append("RECENT CHANNEL POSTS: None")

        return lines
    except Exception as e:
        print(f"⚠️ Personal channel fetch error: {e}")
        return ["OWNER LINKED PERSONAL CHANNEL: Unavailable"]


async def fetch_owner_context(client, genai_client=None, models=None):
    me = await client.get_me()
    owner_context_cache["owner_id"] = me.id
    first_name = me.first_name or "Unknown"
    last_name = me.last_name or "None"
    username = f"@{me.username}" if me.username else "None"
    premium = "Yes" if getattr(me, "premium", False) else "No"
    bio = "None"
    personal_channel_id = None
    full_user = None

    try:
        full_me = await client(functions.users.GetFullUserRequest("me"))
        full_user = full_me.full_user
        if full_user.about:
            bio = full_user.about
        personal_channel_id = getattr(full_user, "personal_channel_id", None)
    except Exception as e:
        print(f"⚠️ Owner full profile error: {e}")

    owner_context_cache["channel_id"] = personal_channel_id

    lines = [
        "OWNER (YOUR) PROFILE INFORMATION:",
        f"First name: {first_name}",
        f"Last name: {last_name}",
        f"Username: {username}",
        f"Telegram ID: {me.id}",
        f"Premium: {premium}",
        f"Bio: {bio}",
    ]

    rating_lines = format_stars_rating_lines(full_user, include_pending=True)
    music_lines, gifts_lines, photo_lines, channel_lines = await asyncio.gather(
        fetch_saved_music_lines(client, full_user),
        fetch_gifts_lines(client, full_user),
        fetch_profile_photos_lines(client, genai_client=genai_client, models=models),
        fetch_personal_channel_lines(client, personal_channel_id),
    )

    lines.extend(rating_lines)
    lines.extend(music_lines)
    lines.extend(gifts_lines)
    lines.extend(photo_lines)
    lines.extend(channel_lines)

    return "\n".join(lines)


async def _refresh_owner_context(client, genai_client=None, models=None):
    async with owner_context_lock:
        try:
            context_text = await fetch_owner_context(
                client,
                genai_client=genai_client,
                models=models,
            )
            owner_context_cache["text"] = context_text
            owner_context_cache["updated_at"] = time.time()
            return context_text
        except Exception as e:
            print(f"⚠️ Background owner context refresh error: {e}")
            return owner_context_cache["text"]


def schedule_owner_refresh(client, genai_client=None, models=None, delay=AUTO_REFRESH_DEBOUNCE):
    global owner_debounce_task

    if owner_debounce_task and not owner_debounce_task.done():
        owner_debounce_task.cancel()

    async def _delayed():
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            await _refresh_owner_context(
                client,
                genai_client=genai_client,
                models=models,
            )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"⚠️ Scheduled owner refresh error: {e}")

    owner_debounce_task = asyncio.create_task(_delayed())


def register_owner_auto_refresh(client, genai_client=None, models=None):
    global owner_auto_refresh_registered
    if owner_auto_refresh_registered:
        return
    owner_auto_refresh_registered = True

    @client.on(events.Raw)
    async def handle_owner_profile_update(update):
        cls_name = type(update).__name__
        if cls_name not in ("UpdateUser", "UpdateUserName", "UpdateUserPhoto"):
            return
        owner_id = owner_context_cache.get("owner_id")
        if owner_id is None:
            try:
                me = await client.get_me()
                owner_id = me.id
                owner_context_cache["owner_id"] = owner_id
            except Exception:
                return
        if getattr(update, "user_id", None) == owner_id:
            schedule_owner_refresh(client, genai_client=genai_client, models=models)

    @client.on(events.NewMessage())
    async def handle_owner_channel_post(event):
        channel_id = owner_context_cache.get("channel_id")
        if not channel_id:
            return
        peer = getattr(event.message, "peer_id", None)
        if getattr(peer, "channel_id", None) == channel_id:
            schedule_owner_refresh(client, genai_client=genai_client, models=models)


async def get_owner_context(client, genai_client=None, models=None, force_refresh=False):
    global owner_refresh_task

    if force_refresh:
        return await _refresh_owner_context(
            client,
            genai_client=genai_client,
            models=models,
        )

    now = time.time()
    if owner_context_cache["text"]:
        if now - owner_context_cache["updated_at"] >= OWNER_CONTEXT_TTL:
            if owner_refresh_task is None or owner_refresh_task.done():
                owner_refresh_task = asyncio.create_task(
                    _refresh_owner_context(
                        client,
                        genai_client=genai_client,
                        models=models,
                    )
                )
        return owner_context_cache["text"]

    async with owner_context_lock:
        if owner_context_cache["text"]:
            return owner_context_cache["text"]
        context_text = await fetch_owner_context(
            client,
            genai_client=genai_client,
            models=models,
        )
        owner_context_cache["text"] = context_text
        owner_context_cache["updated_at"] = time.time()
        return context_text
