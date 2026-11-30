# By @aliyhacker
# sender_context version 1
import asyncio
import time

from telethon import functions
from telethon.tl.types import PeerChannel

from functions.owner_context import (
    describe_profile_photo,
    format_gift_object,
    format_music_doc,
    format_stars_rating_lines,
    load_photo_cache,
    save_photo_cache,
)

SENDER_CONTEXT_TTL = 1800
MAX_CACHED_SENDERS = 200
MAX_SENDER_MUSIC = 10
MAX_SENDER_GIFTS = 15
MAX_SENDER_PHOTO_CACHE = 300
SENDER_PHOTO_CACHE_FILE = "sender_photo_cache.json"

sender_cache = {}
sender_refresh_tasks = {}
sender_photo_tasks = {}
sender_photo_lock = asyncio.Lock()


def trim_sender_cache():
    if len(sender_cache) <= MAX_CACHED_SENDERS:
        return
    oldest = sorted(sender_cache.items(), key=lambda kv: kv[1].get("updated_at", 0.0))
    for uid, _ in oldest[: len(sender_cache) - MAX_CACHED_SENDERS]:
        sender_cache.pop(uid, None)


async def fetch_sender_music_lines(client, input_user, full_user):
    tracks = []
    seen_ids = set()

    get_saved_music_req = getattr(functions.users, "GetSavedMusicRequest", None)
    if get_saved_music_req and input_user is not None:
        try:
            res = await client(
                get_saved_music_req(
                    id=input_user,
                    offset=0,
                    limit=MAX_SENDER_MUSIC,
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
        except Exception:
            pass

    pinned_doc = getattr(full_user, "saved_music", None) if full_user else None
    if pinned_doc:
        doc_id = getattr(pinned_doc, "id", None)
        if doc_id not in seen_ids:
            label = format_music_doc(pinned_doc)
            if label:
                tracks.insert(0, label)

    if not tracks:
        return ["Sender profile music: None"]

    lines = [f"Sender profile music ({len(tracks)} pinned):"]
    for idx, track in enumerate(tracks, 1):
        prefix = "[Primary] " if idx == 1 else ""
        lines.append(f"- {prefix}{track}")
    return lines


async def fetch_sender_gifts_lines(client, input_peer, full_user):
    stargifts_count = getattr(full_user, "stargifts_count", None) if full_user else None
    gift_items = []

    get_saved_gifts_req = getattr(functions.payments, "GetSavedStarGiftsRequest", None)
    if get_saved_gifts_req and input_peer is not None:
        try:
            res = await client(
                get_saved_gifts_req(
                    peer=input_peer,
                    offset="",
                    limit=MAX_SENDER_GIFTS,
                )
            )
            total = getattr(res, "count", None)
            if total is not None:
                stargifts_count = total

            for saved in getattr(res, "gifts", []) or []:
                desc = format_gift_object(getattr(saved, "gift", None), saved=saved)
                if desc:
                    gift_items.append(desc)
        except Exception:
            pass

    if not gift_items and not stargifts_count:
        return ["Sender profile gifts: None"]

    count_label = stargifts_count if stargifts_count is not None else len(gift_items)
    lines = [f"Sender profile gifts (total: {count_label}):"]
    if gift_items:
        for item in gift_items:
            lines.append(f"- {item}")
    return lines


async def fetch_sender_channel_lines(client, personal_channel_id):
    if not personal_channel_id:
        return []
    try:
        try:
            channel = await client.get_entity(PeerChannel(personal_channel_id))
        except Exception:
            channel = await client.get_entity(personal_channel_id)
        ch_title = getattr(channel, "title", "Unknown")
        ch_username = f"@{channel.username}" if getattr(channel, "username", None) else "Private"
        return [f"Sender linked channel: {ch_title} ({ch_username})"]
    except Exception:
        return []


async def _analyze_sender_photo_bg(client, user, photo, genai_client, models):
    pid = str(getattr(photo, "id", ""))
    if not pid:
        return
    try:
        img_bytes = await client.download_media(photo, file=bytes)
        if not img_bytes:
            return
        description = await describe_profile_photo(genai_client, models, img_bytes)
        if not description:
            return

        date_obj = getattr(photo, "date", None)
        date_str = date_obj.strftime("%Y-%m-%d") if date_obj else "unknown date"

        async with sender_photo_lock:
            cache = load_photo_cache(SENDER_PHOTO_CACHE_FILE)
            cache[pid] = {
                "description": description,
                "date": date_str,
                "updated_at": time.time(),
            }
            if len(cache) > MAX_SENDER_PHOTO_CACHE:
                oldest = sorted(cache.items(), key=lambda kv: kv[1].get("updated_at", 0.0))
                for k, _ in oldest[: len(cache) - MAX_SENDER_PHOTO_CACHE]:
                    cache.pop(k, None)
            save_photo_cache(cache, SENDER_PHOTO_CACHE_FILE)

        uid = user.id
        entry = sender_cache.get(uid)
        if entry and entry.get("photo_id") == pid:
            placeholder = f"Sender current avatar [{date_str}]"
            replacement = f"Sender current avatar [{date_str}]: {description}"
            if placeholder in entry["text"] and replacement not in entry["text"]:
                entry["text"] = entry["text"].replace(placeholder, replacement, 1)
    except Exception as e:
        print(f"⚠️ Sender photo analysis error: {e}")


async def fetch_sender_photo_info(client, user, genai_client=None, models=None):
    try:
        photos = await client.get_profile_photos(user, limit=1)
    except Exception:
        return [], None

    total = getattr(photos, "total", len(photos))
    if not photos:
        return ["Sender profile photos: None"], None

    photo = photos[0]
    pid = str(getattr(photo, "id", ""))
    date_obj = getattr(photo, "date", None)
    date_str = date_obj.strftime("%Y-%m-%d") if date_obj else "unknown date"

    photo_cache = load_photo_cache(SENDER_PHOTO_CACHE_FILE)
    cached = photo_cache.get(pid)
    description = cached.get("description") if isinstance(cached, dict) else None

    if not description and genai_client and models and pid:
        task = sender_photo_tasks.get(pid)
        if task is None or task.done():
            sender_photo_tasks[pid] = asyncio.create_task(
                _analyze_sender_photo_bg(client, user, photo, genai_client, models)
            )

    lines = [f"Sender profile photos count: {total}"]
    if description:
        lines.append(f"Sender current avatar [{date_str}]: {description}")
    else:
        lines.append(f"Sender current avatar [{date_str}]")
    return lines, pid


async def fetch_sender_context(client, user, genai_client=None, models=None):
    first_name = user.first_name or "Unknown"
    last_name = user.last_name or "None"
    username = f"@{user.username}" if user.username else "None"
    user_type = "Bot" if getattr(user, "bot", False) else "User"
    premium = "Yes" if getattr(user, "premium", False) else "No"
    verified = "Yes" if getattr(user, "verified", False) else "No"
    bio = "None"
    full_user = None
    personal_channel_id = None

    try:
        full_res = await client(functions.users.GetFullUserRequest(user))
        full_user = full_res.full_user
        if full_user.about:
            bio = full_user.about
        personal_channel_id = getattr(full_user, "personal_channel_id", None)
    except Exception:
        pass

    try:
        input_peer = await client.get_input_entity(user)
    except Exception:
        input_peer = None

    lines = [
        "SENDER PROFILE INFORMATION:",
        f"First name: {first_name}",
        f"Last name: {last_name}",
        f"Username: {username}",
        f"Telegram ID: {user.id}",
        f"Account type: {user_type}",
        f"Premium: {premium}",
        f"Verified: {verified}",
        f"Bio: {bio}",
    ]

    rating_lines = format_stars_rating_lines(full_user, include_pending=False)
    music_lines, gifts_lines, (photo_lines, photo_id), channel_lines = await asyncio.gather(
        fetch_sender_music_lines(client, input_peer, full_user),
        fetch_sender_gifts_lines(client, input_peer, full_user),
        fetch_sender_photo_info(client, user, genai_client=genai_client, models=models),
        fetch_sender_channel_lines(client, personal_channel_id),
    )

    lines.extend(rating_lines)
    lines.extend(channel_lines)
    lines.extend(photo_lines)
    lines.extend(music_lines)
    lines.extend(gifts_lines)

    return "\n".join(lines), photo_id


async def _refresh_sender_context(client, user, genai_client=None, models=None):
    try:
        text, photo_id = await fetch_sender_context(
            client,
            user,
            genai_client=genai_client,
            models=models,
        )
        sender_cache[user.id] = {
            "text": text,
            "photo_id": photo_id,
            "updated_at": time.time(),
        }
        trim_sender_cache()
        return text
    except Exception as e:
        print(f"⚠️ Sender context refresh error: {e}")
        entry = sender_cache.get(user.id)
        return entry["text"] if entry else ""


async def get_sender_context(client, user, genai_client=None, models=None, force_refresh=False):
    uid = user.id
    if force_refresh:
        return await _refresh_sender_context(client, user, genai_client=genai_client, models=models)

    now = time.time()
    cached = sender_cache.get(uid)
    if cached and cached.get("text"):
        if now - cached.get("updated_at", 0.0) >= SENDER_CONTEXT_TTL:
            task = sender_refresh_tasks.get(uid)
            if task is None or task.done():
                sender_refresh_tasks[uid] = asyncio.create_task(
                    _refresh_sender_context(client, user, genai_client=genai_client, models=models)
                )
        return cached["text"]

    return await _refresh_sender_context(client, user, genai_client=genai_client, models=models)
