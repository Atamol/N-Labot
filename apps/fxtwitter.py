import asyncio
import contextlib
import logging
import re
from collections import deque
from datetime import timedelta

import aiohttp
import discord

log = logging.getLogger(__name__)

# fx_links is ported from fxLinks in NoCapManager src/fxtwitter.mjs. Keep the two in step

# JS's \s, since Python's also takes U+001C-U+001F and U+0085 but not U+FEFF
_WS = "".join(map(chr, (
    0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0xA0, 0x1680, *range(0x2000, 0x200B),
    0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF,
)))
# The query ends before trailing punctuation, and the path before ) | * ~ so markdown around a link stays whole
LINK = re.compile(
    rf"https?://(?:(?:www|mobile)\.)?(?:x|twitter)\.com(?![\w.-])"
    rf"([^{_WS}<>?|()\[\]*~`\"]*)"
    rf"(\?(?:[\w\-.%=&+#/:@!$',;?]*[\w\-%=&+#/@$])?)?",
    # \w and case folding are ASCII only in JS. Without this \w takes kanji and s also matches U+017F
    re.IGNORECASE | re.ASCII,
)
# nicovideo.gay has no sp host, and serves only /watch/ pages
NICO = re.compile(r"https?://(?:(?:www|sp)\.)?nicovideo\.jp(?=/watch/)", re.IGNORECASE | re.ASCII)
SCHEME = re.compile(r"https?://", re.IGNORECASE | re.ASCII)
URL_STOP = frozenset(_WS + "<>()[]|")
GLUED = re.compile(rf"[^{_WS}\x00-\x7f]")
CODE = re.compile(r"(```[\s\S]*?```|`[^`\n]+`)")
# Markdown that only works at the start of a line, so it would break after the author mention
BLOCK = re.compile(r"(?:#{1,3} |-# |>>> |> |[-*] |\d+\. |```)")

SEEN_MAX = 200
# Older posts came in late, after a reconnect, and people may have replied to them by now
MAX_AGE = timedelta(seconds=30)
# discord.py waits 300 s before giving up, past the few minutes Discord keeps a nonce
ATTEMPT = 30
# Other kinds have no text of their own to post again
KINDS = (discord.MessageType.default, discord.MessageType.reply)
# Without history the post can't be checked or replied to, and without embed links the copy has no preview
NEEDED = ("read_message_history", "manage_messages", "embed_links")
NO_MENTIONS = discord.AllowedMentions.none()

_seen = deque(maxlen=SEEN_MAX)
_reported = {}


def _in_url(text, at):
    # Archive links hold the original URL, which must stay. JS uses a variable-width lookbehind, which re lacks
    start = at
    while start and text[start - 1] not in URL_STOP:
        start -= 1
    return SCHEME.search(text, start, at) is not None


def _outside_code(text, sub):
    return "".join(p if i % 2 else sub(p) for i, p in enumerate(CODE.split(text or "")))


def fx_links(text):
    changed = False

    def turn(m):
        nonlocal changed
        part, at = m.string, m.start()
        if _in_url(part, at):
            return m.group()
        changed = True
        path, query = m.group(1), m.group(2) or ""
        before = part[:at]
        # The underscore closing _italics_ reads as the end of the query
        close = min(len(before) - len(before.rstrip("_")), len(query) - len(query.rstrip("_")))
        # Text glued on after the query was part of the link, and would run into the path once the query is gone
        gap = " " if query and GLUED.match(part, m.end()) else ""
        return f"https://fxtwitter.com{path}{'_' * close}{gap}"

    out = _outside_code(text, lambda p: LINK.sub(turn, p))
    return out if changed else None


def nico_links(text):
    changed = False

    def turn(m):
        nonlocal changed
        if _in_url(m.string, m.start()):
            return m.group()
        changed = True
        return "https://www.nicovideo.gay"

    out = _outside_code(text, lambda p: NICO.sub(turn, p))
    return out if changed else None


def copy_text(author, text):
    content, changed = text, False
    for links in (fx_links, nico_links):
        out = links(content)
        if out is not None:
            content, changed = out, True
    if not changed:
        return None
    sep = "\n" if BLOCK.match(content) else " "
    content = f"{author.mention}:{sep}{content}"
    return content if len(content) <= 2000 else None


def _can_swap(channel, me):
    try:
        perms = channel.permissions_for(me)
    except discord.ClientException:
        return False
    if not (perms.send_messages_in_threads if isinstance(channel, discord.Thread) else perms.send_messages):
        return False
    missing = [p for p in NEEDED if not getattr(perms, p)]
    if missing:
        if _reported.get(channel.id) != missing:
            _reported[channel.id] = missing
            log.warning("skip #%s (%d): missing %s", channel, channel.id, ", ".join(missing))
        return False
    _reported.pop(channel.id, None)
    return True


async def _again_on_drop(call):
    # Both are safe to repeat: a send for its nonce, and a delete since a gone post is a 404
    try:
        return await asyncio.wait_for(call(), ATTEMPT)
    except (TimeoutError, aiohttp.ClientConnectionError):
        return await asyncio.wait_for(call(), ATTEMPT)


async def _still_there(channel, message_id):
    try:
        await channel.fetch_message(message_id)
        return True
    except Exception:
        return False


async def _swap(message):
    channel = message.channel
    # The post may have been edited or deleted since, and reactions or a thread on it would go with it
    try:
        current = await channel.fetch_message(message.id)
    except discord.NotFound:
        return
    if current.reactions or current.thread:
        return
    content = copy_text(message.author, current.content)
    if content is None:
        return
    reference = None
    if message.type is discord.MessageType.reply and message.reference and message.reference.message_id:
        reference = discord.MessageReference(
            message_id=message.reference.message_id,
            channel_id=channel.id,
            guild_id=message.guild.id,
            fail_if_not_exists=False,
        )
    # discord.py adds enforce_nonce, so its own retry after a 5xx also gets the first copy back
    copy = await _again_on_drop(lambda: channel.send(
        content, allowed_mentions=NO_MENTIONS, reference=reference, mention_author=False, nonce=message.id,
    ))
    try:
        await _again_on_drop(message.delete)
    except discord.NotFound:
        return
    except Exception:
        # A 4xx can follow a 5xx that did delete it. Taking the copy back then would lose both
        if await _still_there(channel, message.id):
            with contextlib.suppress(Exception):
                await copy.delete()
        raise


async def on_message(message):
    if message.guild is None or message.author.bot or message.webhook_id:
        return
    if message.type not in KINDS or message.attachments or message.stickers or message.poll:
        return
    # The first post of a forum thread holds the thread up
    if message.id == message.channel.id:
        return
    if discord.utils.utcnow() - message.created_at > MAX_AGE:
        return
    if not isinstance(message.author, discord.Member) or copy_text(message.author, message.content) is None:
        return
    if message.id in _seen:
        return
    _seen.append(message.id)
    me = message.guild.me
    if me is None or not _can_swap(message.channel, me):
        return
    # The copy must not show a preview the channel denies its author
    if not message.channel.permissions_for(message.author).embed_links:
        return
    try:
        await _swap(message)
    except Exception:
        log.exception("swap failed in #%s (%d)", message.channel, message.channel.id)
