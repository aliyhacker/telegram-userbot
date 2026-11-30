# By @aliyhacker
# autoreply version 10
import asyncio
import io
import json
import os
import re
import time
import zipfile
import xml.etree.ElementTree as ET

from google import genai
from google.genai import types
from telethon import events, functions
from telethon.tl.types import (
    DocumentAttributeAnimated,
    DocumentAttributeAudio,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    MessageMediaDocument,
    MessageMediaPhoto,
    MessageMediaStory,
    ReactionEmoji,
)

from config import (
    GEMINI_API_KEY,
    AUTO_REPLY_PROMPT,
    AUTO_REPLY_PROFILE_PROMPT,
    EXCLUDE_USERS,
    CLOUDFLARE_WORKER_URL,
)
from functions.owner_context import (
    format_gift_object,
    get_owner_context,
    register_owner_auto_refresh,
    schedule_owner_refresh,
)
from functions.sender_context import get_sender_context

MAX_LEN = 10
MEMORY_FILE = "autoreply_memory.json"
EXCLUDE_FILE = "autoreply_exclude.json"
MODEL_TIMEOUT = 25.0

MAX_POST_CHARS = 700
MAX_REPLY_CHARS = 1200

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_AUDIO_BYTES = 5 * 1024 * 1024
MAX_AUDIO_SECONDS = 180
MAX_VIDEO_BYTES = 10 * 1024 * 1024
MAX_VIDEO_SECONDS = 45
MAX_GIF_BYTES = 5 * 1024 * 1024
MAX_GIF_SECONDS = 15
MAX_DOC_BYTES = 10 * 1024 * 1024
MAX_DOC_CHARS = 12000

TEXT_FILE_EXTENSIONS = {
    ".txt", ".md", ".csv", ".json", ".xml", ".yaml", ".yml",
    ".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".css",
    ".sql", ".sh", ".bash", ".log", ".ini", ".cfg", ".env",
    ".c", ".cpp", ".h", ".java", ".go", ".rs", ".php",
}

autoreply_enabled = True

REACTION_COOLDOWN = 30
last_reaction_time = {}
memory_lock = asyncio.Lock()

GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-pro-preview",
]

genai_client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options=types.HttpOptions(
        base_url=CLOUDFLARE_WORKER_URL
    ),
)

AI_RESPONSE_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "reply": types.Schema(type=types.Type.BOOLEAN),
        "reaction": types.Schema(type=types.Type.BOOLEAN),
        "emoji": types.Schema(type=types.Type.STRING),
        "text": types.Schema(type=types.Type.STRING),
    },
    required=["reply", "reaction", "emoji", "text"],
)

ALLOWED_REACTIONS = {
    "👍", "👎", "❤️", "🔥", "🥰", "👏", "😁",
    "😢", "😱", "🤔", "🤯", "🤬", "😡", "🥳",
    "🎉", "💯", "🤣", "😂", "😮", "😇", "🙏",
}


def load_excluded():
    users = set(EXCLUDE_USERS)
    if os.path.exists(EXCLUDE_FILE):
        try:
            with open(EXCLUDE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    users.update(int(x) for x in data)
        except Exception:
            pass
    return users


def save_excluded(users_set):
    with open(EXCLUDE_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(list(users_set)), f, indent=2)


excluded_users = load_excluded()


def load_memory():
    if not os.path.exists(MEMORY_FILE):
        return {}
    try:
        with open(MEMORY_FILE, "r", encoding="utf-8") as file:
            return json.load(file)
    except Exception:
        return {}


def save_memory(memory):
    with open(MEMORY_FILE, "w", encoding="utf-8") as file:
        json.dump(memory, file, ensure_ascii=False, indent=2)


def trim_memory(memory, chat_id):
    if len(memory[chat_id]) > MAX_LEN:
        memory[chat_id] = memory[chat_id][-MAX_LEN:]


def truncate_text(text, max_chars):
    text = (text or "").strip()
    if len(text) > max_chars:
        return text[:max_chars] + "..."
    return text


def get_doc_filename(msg):
    file_obj = getattr(msg, "file", None)
    name = getattr(file_obj, "name", None) if file_obj else None
    return (name or "").strip()


def get_sticker_emoji(msg):
    doc = getattr(msg, "document", None)
    if not doc:
        return ""
    for attr in getattr(doc, "attributes", []) or []:
        if isinstance(attr, DocumentAttributeSticker):
            return (getattr(attr, "alt", None) or "").strip()
    return ""


def extract_gift_action_context(msg):
    action = getattr(msg, "action", None)
    if not action:
        return ""
    cls_name = type(action).__name__
    if "StarGift" not in cls_name:
        return ""
    gift = getattr(action, "gift", None)
    gift_desc = format_gift_object(gift, action=action)
    if gift_desc:
        return f"[User just sent you a Telegram Gift in this chat: {gift_desc}]"
    return "[User just sent you a Telegram Gift in this chat]"


def is_story_message(msg):
    if not msg:
        return False
    return isinstance(getattr(msg, "media", None), MessageMediaStory)


def is_sticker_message(msg):
    if not msg:
        return False
    if getattr(msg, "sticker", None):
        return True
    doc = getattr(msg, "document", None)
    if not doc:
        return False
    mime = (getattr(doc, "mime_type", "") or "").lower()
    if mime == "application/x-tgsticker":
        return True
    for attr in getattr(doc, "attributes", []) or []:
        if isinstance(attr, DocumentAttributeSticker):
            return True
    return False


def is_gif_message(msg):
    if not msg or is_sticker_message(msg):
        return False
    if getattr(msg, "gif", None):
        return True
    doc = getattr(msg, "document", None)
    if not doc:
        return False
    for attr in getattr(doc, "attributes", []) or []:
        if isinstance(attr, DocumentAttributeAnimated):
            return True
    return False


def is_image_message(msg):
    if not msg or is_sticker_message(msg):
        return False
    if getattr(msg, "photo", None):
        return True
    doc = getattr(msg, "document", None)
    mime = (getattr(doc, "mime_type", "") or "").lower()
    if doc and mime.startswith("image/"):
        return True
    return False


def is_audio_message(msg):
    if not msg:
        return False
    if getattr(msg, "voice", None) or getattr(msg, "audio", None):
        return True
    doc = getattr(msg, "document", None)
    mime = (getattr(doc, "mime_type", "") or "").lower()
    if doc and mime.startswith("audio/"):
        return True
    return False


def is_video_message(msg):
    if not msg or is_sticker_message(msg) or is_gif_message(msg):
        return False
    if getattr(msg, "video", None) or getattr(msg, "video_note", None):
        return True
    doc = getattr(msg, "document", None)
    mime = (getattr(doc, "mime_type", "") or "").lower()
    if doc and mime.startswith("video/"):
        return True
    return False


def is_supported_doc_message(msg):
    if not msg:
        return False
    doc = getattr(msg, "document", None)
    if not doc:
        return False
    if (
        is_sticker_message(msg)
        or is_gif_message(msg)
        or is_image_message(msg)
        or is_audio_message(msg)
        or is_video_message(msg)
    ):
        return False

    mime = (getattr(doc, "mime_type", "") or "").lower()
    fname = get_doc_filename(msg).lower()
    _, ext = os.path.splitext(fname)

    if mime == "application/pdf" or ext == ".pdf":
        return True
    if (
        mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        or ext == ".docx"
    ):
        return True
    if mime.startswith("text/") or mime in ("application/json", "application/xml"):
        return True
    if ext in TEXT_FILE_EXTENSIONS:
        return True
    return False


def has_supported_attachment(msg):
    return (
        is_story_message(msg)
        or is_sticker_message(msg)
        or is_gif_message(msg)
        or is_image_message(msg)
        or is_audio_message(msg)
        or is_video_message(msg)
        or is_supported_doc_message(msg)
    )


def extract_docx_text(file_bytes, max_chars=MAX_DOC_CHARS):
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            if "word/document.xml" not in zf.namelist():
                return ""
            xml_content = zf.read("word/document.xml")
        tree = ET.fromstring(xml_content)
        paragraphs = []
        for elem in tree.iter():
            if elem.tag.endswith("}p"):
                texts = [t.text for t in elem.iter() if t.tag.endswith("}t") and t.text]
                if texts:
                    paragraphs.append("".join(texts))
        full_text = "\n".join(paragraphs).strip()
        if len(full_text) > max_chars:
            full_text = full_text[:max_chars] + "\n...[text truncated]"
        return full_text
    except Exception as e:
        print(f"⚠️ Error reading DOCX file: {e}")
        return ""


def extract_plain_text(file_bytes, max_chars=MAX_DOC_CHARS):
    try:
        text = file_bytes.decode("utf-8", errors="replace").strip()
        if len(text) > max_chars:
            text = text[:max_chars] + "\n...[text truncated]"
        return text
    except Exception as e:
        print(f"⚠️ Error reading text file: {e}")
        return ""


async def get_peer_display_name(client, peer, fallback_name=None):
    if peer is not None:
        try:
            entity = await client.get_entity(peer)
            title = getattr(entity, "title", None)
            username = getattr(entity, "username", None)
            if title:
                return f"{title} (@{username})" if username else title
            first_name = getattr(entity, "first_name", "") or ""
            last_name = getattr(entity, "last_name", "") or ""
            full_name = f"{first_name} {last_name}".strip()
            if full_name:
                return f"{full_name} (@{username})" if username else full_name
            if username:
                return f"@{username}"
        except Exception:
            pass
    if fallback_name:
        return str(fallback_name).strip()
    return None


async def fetch_story_item(client, peer, story_id):
    if peer is None or story_id is None:
        return None
    try:
        try:
            input_peer = await client.get_input_entity(peer)
        except Exception:
            input_peer = peer
        res = await client(
            functions.stories.GetStoriesByIDRequest(
                peer=input_peer,
                id=[int(story_id)],
            )
        )
        stories = getattr(res, "stories", None) or []
        return stories[0] if stories else None
    except Exception as e:
        print(f"⚠️ Story fetch error: {e}")
        return None


async def extract_raw_media_attachment(client, media, label_prefix="", caption=""):
    if not media:
        return None

    prefix = f"{label_prefix}_" if label_prefix else ""

    if isinstance(media, MessageMediaPhoto):
        data = await client.download_media(media, file=bytes)
        if not data:
            return None
        if len(data) > MAX_IMAGE_BYTES:
            return {
                "kind": "rejected",
                "text": "[User referenced an image larger than 5 MB — unable to open due to file size]",
                "label": f"{prefix}image_too_large",
            }
        return {
            "kind": "image",
            "bytes": data,
            "mime": "image/jpeg",
            "label": f"{prefix}image",
            "caption": caption,
        }

    if isinstance(media, MessageMediaDocument) and getattr(media, "document", None):
        doc = media.document
        mime = (getattr(doc, "mime_type", "") or "").strip().lower()
        file_size = getattr(doc, "size", 0) or 0
        duration = 0
        for attr in getattr(doc, "attributes", []) or []:
            if isinstance(attr, (DocumentAttributeVideo, DocumentAttributeAudio)):
                duration = getattr(attr, "duration", 0) or 0
                break

        if mime.startswith("video/"):
            if file_size > MAX_VIDEO_BYTES or duration > MAX_VIDEO_SECONDS:
                return {
                    "kind": "rejected",
                    "text": "[This video exceeds technical limits (45 seconds or 10 MB). Please send a shorter video or describe its contents in text.]",
                    "label": f"{prefix}video_too_large",
                }
            data = await client.download_media(media, file=bytes)
            if data:
                return {
                    "kind": "video",
                    "bytes": data,
                    "mime": mime or "video/mp4",
                    "label": f"{prefix}video",
                    "caption": caption,
                }
            return None

        if mime.startswith("image/"):
            if file_size > MAX_IMAGE_BYTES:
                return {
                    "kind": "rejected",
                    "text": "[User referenced an image larger than 5 MB — unable to open due to file size]",
                    "label": f"{prefix}image_too_large",
                }
            data = await client.download_media(media, file=bytes)
            if data:
                return {
                    "kind": "image",
                    "bytes": data,
                    "mime": mime,
                    "label": f"{prefix}image",
                    "caption": caption,
                }
            return None

        if mime.startswith("audio/"):
            if file_size > MAX_AUDIO_BYTES or duration > MAX_AUDIO_SECONDS:
                return {
                    "kind": "rejected",
                    "text": "[User referenced audio longer than 3 minutes or larger than 5 MB — unable to process]",
                    "label": f"{prefix}audio_too_large",
                }
            data = await client.download_media(media, file=bytes)
            if data:
                return {
                    "kind": "audio",
                    "bytes": data,
                    "mime": mime,
                    "label": f"{prefix}audio",
                    "caption": caption,
                }
            return None

    return None


async def extract_story_attachment(client, story):
    if not story or not getattr(story, "media", None):
        return {
            "kind": "rejected",
            "text": "[User referenced a Telegram Story, but it is expired or unavailable]",
            "label": "story_unavailable",
        }

    caption = (getattr(story, "caption", None) or "").strip()
    attachment = await extract_raw_media_attachment(
        client,
        story.media,
        label_prefix="story",
        caption=caption,
    )
    if attachment:
        return attachment

    if caption:
        return {
            "kind": "doc_text",
            "text": f"[Telegram Story caption]\n{caption}",
            "label": "story_text",
        }
    return None


async def extract_story_from_message(client, msg):
    story_media = msg.media
    story = getattr(story_media, "story", None)
    if not story or not getattr(story, "media", None):
        story = await fetch_story_item(client, story_media.peer, story_media.id)
    return await extract_story_attachment(client, story)


async def extract_media_from_message(client, target_msg):
    if not target_msg:
        return None

    if is_story_message(target_msg):
        return await extract_story_from_message(client, target_msg)

    doc = getattr(target_msg, "document", None)
    file_obj = getattr(target_msg, "file", None)
    file_size = getattr(doc, "size", 0) or getattr(file_obj, "size", 0) or 0
    duration = getattr(file_obj, "duration", 0) or 0
    fname = get_doc_filename(target_msg)
    mime = (getattr(doc, "mime_type", "") or "").strip().lower()

    if is_sticker_message(target_msg):
        emoji = get_sticker_emoji(target_msg)
        note = f"[Telegram sticker | emoji: {emoji}]" if emoji else "[Telegram sticker]"
        label_suffix = f":{emoji}" if emoji else ""

        if mime.startswith("image/"):
            if file_size <= MAX_IMAGE_BYTES:
                data = await client.download_media(target_msg, file=bytes)
                if data:
                    return {
                        "kind": "image",
                        "bytes": data,
                        "mime": mime or "image/webp",
                        "label": f"sticker{label_suffix}",
                        "note": note,
                    }

        if mime.startswith("video/"):
            if file_size <= MAX_GIF_BYTES and duration <= MAX_GIF_SECONDS:
                data = await client.download_media(target_msg, file=bytes)
                if data:
                    return {
                        "kind": "video",
                        "bytes": data,
                        "mime": mime or "video/webm",
                        "label": f"video_sticker{label_suffix}",
                        "note": note,
                    }

        try:
            thumb_bytes = await client.download_media(target_msg, thumb=-1, file=bytes)
            if thumb_bytes and len(thumb_bytes) <= MAX_IMAGE_BYTES:
                return {
                    "kind": "image",
                    "bytes": thumb_bytes,
                    "mime": "image/jpeg",
                    "label": f"animated_sticker{label_suffix}",
                    "note": f"[Animated Telegram sticker preview | emoji: {emoji}]" if emoji else "[Animated Telegram sticker preview]",
                }
        except Exception:
            pass

        return {
            "kind": "doc_text",
            "text": f"[User sent an animated Telegram sticker with emoji: {emoji}]" if emoji else "[User sent an animated Telegram sticker]",
            "label": f"animated_sticker{label_suffix}",
        }

    if is_gif_message(target_msg):
        if file_size > MAX_GIF_BYTES or duration > MAX_GIF_SECONDS:
            return {
                "kind": "rejected",
                "text": f"[User sent a GIF exceeding limits ({MAX_GIF_SECONDS} seconds or 5 MB) — unable to process]",
                "label": "gif_too_large",
            }
        gif_mime = mime if mime.startswith(("video/", "image/")) else "video/mp4"
        data = await client.download_media(target_msg, file=bytes)
        if data:
            kind = "image" if gif_mime.startswith("image/") else "video"
            return {
                "kind": kind,
                "bytes": data,
                "mime": gif_mime,
                "label": "gif",
                "note": "[Telegram reaction GIF clip]",
            }
        return None

    if is_image_message(target_msg):
        if file_size > MAX_IMAGE_BYTES:
            return {
                "kind": "rejected",
                "text": "[User sent an image larger than 5 MB — unable to open due to file size]",
                "label": "image_too_large",
            }
        img_mime = "image/jpeg" if getattr(target_msg, "photo", None) else (mime or "image/jpeg")
        data = await client.download_media(target_msg, file=bytes)
        if data:
            return {"kind": "image", "bytes": data, "mime": img_mime, "label": "image"}
        return None

    if is_audio_message(target_msg):
        if file_size > MAX_AUDIO_BYTES or duration > MAX_AUDIO_SECONDS:
            return {
                "kind": "rejected",
                "text": "[User sent audio longer than 3 minutes or larger than 5 MB — unable to process]",
                "label": "audio_too_large",
            }
        aud_mime = mime or ("audio/ogg" if getattr(target_msg, "voice", None) else "audio/mpeg")
        data = await client.download_media(target_msg, file=bytes)
        if data:
            return {"kind": "audio", "bytes": data, "mime": aud_mime, "label": "audio"}
        return None

    if is_video_message(target_msg):
        if file_size > MAX_VIDEO_BYTES or duration > MAX_VIDEO_SECONDS:
            return {
                "kind": "rejected",
                "text": "[This video exceeds our technical limits (45 seconds or 10 MB). Please send a shorter video or describe its contents in text. Thank you for your understanding!]",
                "label": "video_too_large",
            }
        vid_mime = mime or "video/mp4"
        data = await client.download_media(target_msg, file=bytes)
        if data:
            return {"kind": "video", "bytes": data, "mime": vid_mime, "label": "video"}
        return None

    if is_supported_doc_message(target_msg):
        display_name = fname or "document"
        if file_size > MAX_DOC_BYTES:
            return {
                "kind": "rejected",
                "text": f"[User sent a document named '{display_name}' larger than 10 MB — unable to open due to file size]",
                "label": "doc_too_large",
            }

        data = await client.download_media(target_msg, file=bytes)
        if not data:
            return None

        _, ext = os.path.splitext(fname.lower())
        if mime == "application/pdf" or ext == ".pdf":
            return {
                "kind": "pdf",
                "bytes": data,
                "mime": "application/pdf",
                "label": f"pdf:{display_name}",
            }

        if (
            mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            or ext == ".docx"
        ):
            extracted = await asyncio.to_thread(extract_docx_text, data)
            if not extracted:
                extracted = "(The Word document is empty or its text could not be extracted)"
            return {
                "kind": "doc_text",
                "text": f"[Document: {display_name}]\n{extracted}",
                "label": f"docx:{display_name}",
            }

        extracted = await asyncio.to_thread(extract_plain_text, data)
        if not extracted:
            extracted = "(File is empty)"
        return {
            "kind": "doc_text",
            "text": f"[File: {display_name}]\n{extracted}",
            "label": f"file:{display_name}",
        }

    return None


async def extract_message_context(client, event):
    msg = event.message
    context_parts = []
    attachment = None

    gift_action_text = extract_gift_action_context(msg)
    if gift_action_text:
        context_parts.append(gift_action_text)

    fwd = getattr(msg, "fwd_from", None)
    if fwd and not is_story_message(msg):
        fwd_source = await get_peer_display_name(
            client,
            getattr(fwd, "from_id", None),
            getattr(fwd, "from_name", None),
        )
        if fwd_source:
            context_parts.append(f"[Forwarded from: {fwd_source}]")

    if is_story_message(msg):
        story_author = await get_peer_display_name(
            client,
            getattr(msg.media, "peer", None),
        )
        if story_author:
            context_parts.append(f"[Forwarded Telegram Story from: {story_author}]")
        else:
            context_parts.append("[Forwarded Telegram Story]")
        attachment = await extract_story_from_message(client, msg)
    elif has_supported_attachment(msg):
        attachment = await extract_media_from_message(client, msg)

    reply_to = getattr(msg, "reply_to", None)
    if reply_to:
        story_id = getattr(reply_to, "story_id", None)
        if story_id:
            story_peer = (
                getattr(reply_to, "peer", None)
                or getattr(reply_to, "user_id", None)
                or getattr(reply_to, "reply_to_peer_id", None)
                or "me"
            )
            story_author = await get_peer_display_name(client, story_peer)
            if story_author:
                context_parts.append(f"[Replying to Telegram Story from: {story_author}]")
            else:
                context_parts.append("[Replying to Telegram Story]")

            story = await fetch_story_item(client, story_peer, story_id)
            if attachment is None:
                attachment = await extract_story_attachment(client, story)
            elif story and getattr(story, "caption", None):
                caption = truncate_text(story.caption, MAX_POST_CHARS)
                if caption:
                    context_parts.append(f"[Story caption]: {caption}")
        else:
            quote_text = (getattr(reply_to, "quote_text", None) or "").strip()
            reply_from = getattr(reply_to, "reply_from", None)
            ext_peer = getattr(reply_to, "reply_to_peer_id", None)
            ext_msg_id = getattr(reply_to, "reply_to_msg_id", None)
            reply_media = getattr(reply_to, "reply_media", None)

            is_external = bool(ext_peer or reply_from)
            if is_external:
                source_peer = ext_peer or (getattr(reply_from, "from_id", None) if reply_from else None)
                source_fallback = getattr(reply_from, "from_name", None) if reply_from else None
                source_name = await get_peer_display_name(client, source_peer, source_fallback)

                if quote_text:
                    quoted = truncate_text(quote_text, MAX_REPLY_CHARS)
                    if source_name:
                        context_parts.append(f'[Quoted from {source_name}]: "{quoted}"')
                    else:
                        context_parts.append(f'[Quoted text]: "{quoted}"')
                elif source_name:
                    context_parts.append(f"[Replying to post from {source_name}]")

                ext_msg = None
                if ext_peer and ext_msg_id:
                    try:
                        ext_msg = await client.get_messages(ext_peer, ids=ext_msg_id)
                    except Exception:
                        ext_msg = None

                if ext_msg:
                    ext_text = (getattr(ext_msg, "text", None) or getattr(ext_msg, "message", None) or "").strip()
                    if ext_text and ext_text != quote_text:
                        context_parts.append(f"[Referenced post]: {truncate_text(ext_text, MAX_REPLY_CHARS)}")
                    if attachment is None and has_supported_attachment(ext_msg):
                        attachment = await extract_media_from_message(client, ext_msg)

                if attachment is None and reply_media is not None:
                    attachment = await extract_raw_media_attachment(client, reply_media, label_prefix="quoted")
            else:
                if quote_text:
                    context_parts.append(f'[Quoted text]: "{truncate_text(quote_text, MAX_REPLY_CHARS)}"')

                reply_msg = None
                try:
                    reply_msg = await event.get_reply_message()
                except Exception:
                    reply_msg = None

                if reply_msg:
                    reply_gift_text = extract_gift_action_context(reply_msg)
                    if reply_gift_text:
                        context_parts.append(f"[Replying to gift message]: {reply_gift_text}")
                    reply_text = (getattr(reply_msg, "text", None) or getattr(reply_msg, "message", None) or "").strip()
                    if reply_text and reply_text != quote_text:
                        who = "owner's message" if getattr(reply_msg, "out", False) else "sender's message"
                        context_parts.append(f"[Replying to {who}]: {truncate_text(reply_text, MAX_REPLY_CHARS)}")
                    if attachment is None and has_supported_attachment(reply_msg):
                        attachment = await extract_media_from_message(client, reply_msg)

    return "\n".join(context_parts).strip(), attachment


async def resolve_target_user(client, event, arg):
    if arg:
        target = int(arg) if arg.isdigit() else arg
        return await client.get_entity(target)
    if event.is_reply:
        reply_msg = await event.get_reply_message()
        if reply_msg:
            return await reply_msg.get_sender()
    if event.is_private:
        return await event.get_chat()
    return None


async def ask_gemini_fallback(system_instruction, history, attachment=None):
    contents = []
    last_idx = len(history) - 1
    for idx, msg in enumerate(history):
        role = "model" if msg.get("role") == "assistant" else "user"
        parts = [types.Part.from_text(text=msg.get("content", ""))]
        if idx == last_idx and role == "user" and attachment:
            kind = attachment.get("kind")
            if kind in ("image", "audio", "video", "pdf") and attachment.get("bytes"):
                if attachment.get("caption"):
                    parts.append(types.Part.from_text(text=f"[Story caption]: {attachment['caption']}"))
                if attachment.get("note"):
                    parts.append(types.Part.from_text(text=attachment["note"]))
                parts.append(
                    types.Part.from_bytes(
                        data=attachment["bytes"],
                        mime_type=attachment["mime"],
                    )
                )
            elif kind in ("doc_text", "rejected") and attachment.get("text"):
                parts.append(types.Part.from_text(text=attachment["text"]))
        contents.append(types.Content(role=role, parts=parts))

    config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        temperature=0.7,
        top_p=0.9,
        max_output_tokens=1200,
        response_mime_type="application/json",
        response_schema=AI_RESPONSE_SCHEMA,
    )

    for model_name in GEMINI_MODELS:
        try:
            response = await asyncio.wait_for(
                genai_client.aio.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                ),
                timeout=MODEL_TIMEOUT,
            )
            text = (response.text or "").strip()
            if text:
                print(f"✅ Responding model: {model_name}")
                return text
        except asyncio.TimeoutError:
            print(f"⏱️ {model_name} did not respond within {MODEL_TIMEOUT}s. Switching to the next model...")
            continue
        except Exception as e:
            print(f"⚠️ {model_name} failed ({e}). Switching to the next model...")
            continue

    print("❌ All Gemini models are busy or returned an error.")
    return None


def parse_ai_response(content):
    if not isinstance(content, str):
        return None

    content = content.strip()
    content = re.sub(r"```json\s*", "", content, flags=re.IGNORECASE)
    content = content.replace("```", "").strip()
    if not content:
        return None

    try:
        result = json.loads(content)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        pass

    json_block = re.search(r"\{[\s\S]*\}", content)
    if json_block:
        try:
            result = json.loads(json_block.group(0))
            if isinstance(result, dict):
                return result
        except json.JSONDecodeError:
            pass

    reply_match = re.search(r'"reply"\s*:\s*(true|false)', content, flags=re.IGNORECASE)
    reaction_match = re.search(r'"reaction"\s*:\s*(true|false)', content, flags=re.IGNORECASE)
    emoji_match = re.search(r'"emoji"\s*:\s*"([^"]*)"', content)
    text_match = re.search(r'"text"\s*:\s*"([^"]*)"', content)

    if reply_match or reaction_match:
        return {
            "reply": reply_match.group(1).lower() == "true" if reply_match else False,
            "reaction": reaction_match.group(1).lower() == "true" if reaction_match else False,
            "emoji": emoji_match.group(1) if emoji_match else "",
            "text": text_match.group(1) if text_match else "",
        }

    if not content.startswith(("{", "[")) and '"reply"' not in content and '"reaction"' not in content:
        return {
            "reply": True,
            "reaction": False,
            "emoji": "",
            "text": content,
        }

    print(f"⚠️ Could not parse AI response:\n{content}")
    return None


def normalize_ai_result(result):
    if not isinstance(result, dict):
        return None

    reply = result.get("reply", False) is True
    reaction = result.get("reaction", False) is True
    emoji = result.get("emoji", "")
    text = result.get("text", "")

    if not isinstance(emoji, str):
        emoji = ""
    if not isinstance(text, str):
        text = ""

    emoji = emoji.strip()
    text = text.strip()

    if emoji not in ALLOWED_REACTIONS:
        reaction = False
        emoji = ""
    if not text:
        reply = False

    return {
        "reply": reply,
        "reaction": reaction,
        "emoji": emoji,
        "text": text,
    }


def register_autoreply(client):
    register_owner_auto_refresh(client, genai_client=genai_client, models=GEMINI_MODELS)

    @client.on(events.NewMessage(outgoing=True, pattern=r"\.autoreply (on|off)$"))
    async def toggle_autoreply(event):
        global autoreply_enabled
        me = await client.get_me()

        if event.sender_id != me.id:
            return await event.edit("❌ Only the owner can control Auto Reply.")

        mode = event.pattern_match.group(1)
        if mode == "on":
            autoreply_enabled = True
            await event.edit(
                "✅ Auto Reply enabled.\n"
                "Text + vision + voice + video + gifs + stickers + gifts + docs + stories + quotes response system is active."
            )
        else:
            autoreply_enabled = False
            await event.edit("🛑 Auto Reply disabled.")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.arrefresh$"))
    async def refresh_owner_info(event):
        await event.edit("🔄 Updating profile, photos, music, gifts, rating, and channel posts...")
        try:
            await get_owner_context(
                client,
                genai_client=genai_client,
                models=GEMINI_MODELS,
                force_refresh=True,
            )
            await event.edit("✅ Owner profile cache updated successfully.")
        except Exception as e:
            await event.edit(f"❌ Error updating: `{e}`")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.arblock(?:\s+(.+))?$"))
    async def block_autoreply_user(event):
        arg = (event.pattern_match.group(1) or "").strip()
        try:
            user = await resolve_target_user(client, event, arg)
            if not user:
                return await event.edit("❌ Please send this in a private chat or enter `@username` / ID.")

            excluded_users.add(user.id)
            save_excluded(excluded_users)
            name = getattr(user, "first_name", str(user.id))
            await event.edit(f"🚫 **{name}** (`{user.id}`) has been added to Auto Reply exceptions.")
        except Exception as e:
            await event.edit(f"❌ Error: `{e}`")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.arunblock(?:\s+(.+))?$"))
    async def unblock_autoreply_user(event):
        arg = (event.pattern_match.group(1) or "").strip()
        try:
            user = await resolve_target_user(client, event, arg)
            if not user:
                return await event.edit("❌ Please send this in a private chat or enter `@username` / ID.")

            if user.id in excluded_users:
                excluded_users.discard(user.id)
                save_excluded(excluded_users)
                name = getattr(user, "first_name", str(user.id))
                await event.edit(f"✅ **{name}** (`{user.id}`) has been removed from the exceptions list.")
            else:
                await event.edit("ℹ️ This user is not on the exceptions list.")
        except Exception as e:
            await event.edit(f"❌ Error: `{e}`")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.arlist$"))
    async def list_excluded_users(event):
        if not excluded_users:
            return await event.edit("📋 The Auto Reply exceptions list is empty.")
        lines = [f"• `{uid}`" for uid in sorted(excluded_users)]
        await event.edit("📋 **Auto Reply Exceptions:**\n" + "\n".join(lines))

    @client.on(events.NewMessage(incoming=True))
    async def handle_autoreply(event):
        if not autoreply_enabled:
            return
        if not event.is_private:
            return

        sender = await event.get_sender()
        if not sender:
            return
        if sender.id in excluded_users:
            return
        if getattr(sender, "bot", False):
            return

        user_msg = (event.text or "").strip()
        has_direct_attachment = has_supported_attachment(event.message)
        has_reply_header = getattr(event.message, "reply_to", None) is not None
        gift_action_text = extract_gift_action_context(event.message)

        if not user_msg and not has_direct_attachment and not has_reply_header and not gift_action_text:
            return

        if gift_action_text:
            schedule_owner_refresh(client, genai_client=genai_client, models=GEMINI_MODELS, delay=2.0)

        profile_context, owner_context, (reply_context, attachment) = await asyncio.gather(
            get_sender_context(client, sender, genai_client=genai_client, models=GEMINI_MODELS),
            get_owner_context(client, genai_client=genai_client, models=GEMINI_MODELS),
            extract_message_context(client, event),
        )
        chat_id = str(event.chat_id)

        parts = []
        if reply_context:
            parts.append(reply_context)
        if has_direct_attachment and not is_story_message(event.message):
            tag = attachment["label"] if attachment else "file"
            parts.append(f"[{tag} sent]")
        if user_msg:
            parts.append(user_msg)

        stored_text = "\n".join(parts).strip()
        if not stored_text and not attachment:
            return

        async with memory_lock:
            memory = load_memory()
            if chat_id not in memory:
                memory[chat_id] = []
            memory[chat_id].append({"role": "user", "content": stored_text})
            trim_memory(memory, chat_id)
            save_memory(memory)
            history_snapshot = list(memory[chat_id])

        system_instruction = (
            f"{AUTO_REPLY_PROMPT}\n\n"
            f"{AUTO_REPLY_PROFILE_PROMPT}\n\n"
            f"{owner_context}\n\n"
            f"{profile_context}"
        )

        try:
            content = await ask_gemini_fallback(
                system_instruction,
                history_snapshot,
                attachment=attachment,
            )
            if not content:
                return

            result = parse_ai_response(content)
            if not result:
                print(f"⚠️ Could not parse AI decision.\n{content}")
                return

            result = normalize_ai_result(result)
            if not result:
                return

            should_reply = result["reply"]
            should_react = result["reaction"]
            emoji = result["emoji"]
            reply_text = result["text"]

            media_tag = attachment["label"] if attachment else ("gift" if gift_action_text else "none")
            print(
                f"🤖 AI decision | "
                f"Reply: {should_reply} | "
                f"Reaction: {should_react} | "
                f"Emoji: {emoji} | "
                f"Attachment: {media_tag}"
            )

            if should_react:
                now = time.time()
                last_time = last_reaction_time.get(chat_id, 0)
                if now - last_time >= REACTION_COOLDOWN:
                    try:
                        await client(
                            functions.messages.SendReactionRequest(
                                peer=event.chat_id,
                                msg_id=event.id,
                                reaction=[ReactionEmoji(emoticon=emoji)],
                            )
                        )
                        last_reaction_time[chat_id] = now
                        print(f"👍 Reaction sent: {emoji}")
                    except Exception as e:
                        print(f"❌ Reaction error: {e}")

            if should_reply:
                async with memory_lock:
                    memory = load_memory()
                    if chat_id not in memory:
                        memory[chat_id] = []
                    memory[chat_id].append({"role": "assistant", "content": reply_text})
                    trim_memory(memory, chat_id)
                    save_memory(memory)
                await event.reply(reply_text)

        except Exception as e:
            print(f"❌ Auto Reply error: {e}")
