"""Optional second Telegram check for a disputed supergroup membership."""
import asyncio
import logging
import os
import time

log = logging.getLogger(__name__)
_client = None
_lock = asyncio.Lock()
_retry_at = 0.0


async def close():
    global _client
    if _client is not None:
        client, _client = _client, None
        await client.disconnect()


async def _lookup(bot, channel_id, uid, api_id, api_hash):
    global _client
    from telethon import TelegramClient, errors, functions, types
    if _client is None:
        # A read-only lookup as the same bot. No user login or session file.
        client = TelegramClient(None, int(api_id), api_hash, receive_updates=False,
                                connection_retries=1, request_retries=1, flood_sleep_threshold=0)
        try:
            await client.start(bot_token=bot.token)
        except (Exception, asyncio.CancelledError):
            await client.disconnect()
            raise
        _client = client
    try:
        result = await _client(functions.channels.GetParticipantRequest(
            types.InputChannel(channel_id, 0), types.InputPeerUser(uid, 0)))
    except errors.UserNotParticipantError:
        return False
    member = result.participant
    if isinstance(member, (types.ChannelParticipant, types.ChannelParticipantAdmin,
                           types.ChannelParticipantCreator)):
        return member.user_id == uid
    if isinstance(member, types.ChannelParticipantBanned):
        # Telegram also represents muted members this way. Check both flags.
        return (isinstance(member.peer, types.PeerUser) and member.peer.user_id == uid
                and not member.left and not member.banned_rights.view_messages)
    return False


async def second_check(bot, chat, uid):
    """Return True only on a fresh lookup for this exact peer. None means unavailable."""
    global _retry_at
    api_id = os.getenv("API_ID", "").strip()
    api_hash = os.getenv("API_HASH", "").strip()
    if not api_id or not api_hash:
        return None
    if time.monotonic() < _retry_at:
        return None
    try:
        async with asyncio.timeout(6):
            if isinstance(chat, str) and chat.startswith("@"):
                chat = (await bot.get_chat(chat)).id
            if not isinstance(chat, int) or chat >= -1000000000000:
                return None
            async with _lock:
                if time.monotonic() < _retry_at:
                    return None
                from telethon import utils
                channel_id, _ = utils.resolve_id(chat)
                return await _lookup(bot, channel_id, uid, api_id, api_hash)
    except Exception as exc:
        _retry_at = time.monotonic() + max(60, getattr(exc, 'seconds', 0))
        log.warning("Secondary membership lookup unavailable (%s)", type(exc).__name__)
        return None
