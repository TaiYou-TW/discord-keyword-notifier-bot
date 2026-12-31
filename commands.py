import asyncio
import io
import os
import re
import sqlite3
from datetime import datetime

import discord
from discord import app_commands

from bot import bot
from config import (
    DEFAULT_COOLDOWN,
    logger,
    ADMIN_USER_IDS,
    RCLONE_REMOTE,
    RECORDING_OUTPUT_DIR,
    REMINDER_MAX_PENDING_PER_USER,
)
from draw import DrawError, draw_winners, parse_draw_options
from reminder import (
    DELIVERY_DM,
    DELIVERY_PUBLIC,
    MAX_MESSAGE_LENGTH as REMINDER_MAX_MESSAGE_LENGTH,
    TARGET_ROLE,
    TARGET_USER,
    TZ as REMINDER_TZ,
    ReminderTimeError,
    parse_reminder_time,
    role_mention_text,
    role_target_error,
)

# How each delivery mode is labelled back to users.
_DELIVERY_LABELS = {
    DELIVERY_DM: "🔔 私訊",
    DELIVERY_PUBLIC: "📢 公開 tag",
}
from summarize import SummarizeError, parse_media_url, parse_video_id

# Discord hard limits we page under: 2000 chars per message content, and for
# embeds 25 fields / ~6000 chars each. These helpers split long output across
# multiple ephemeral follow-up messages so commands don't fail on big servers
# with many linked channels/members.
_CONTENT_LIMIT = 1900
_EMBED_CHAR_BUDGET = 5500


async def _send_paginated_lines(
    interaction: discord.Interaction,
    header: str,
    lines: list[str],
    footer: str | None = None,
) -> None:
    """Send header + lines (+ optional footer) as one or more ephemeral messages,
    each under Discord's content-length limit. Interaction must be deferred."""
    blocks: list[str] = []
    current = header
    for raw in list(lines) + ([footer] if footer else []):
        line = raw if len(raw) <= _CONTENT_LIMIT else raw[:_CONTENT_LIMIT]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > _CONTENT_LIMIT and current:
            blocks.append(current)
            current = line
        else:
            current = candidate
    if current:
        blocks.append(current)
    for block in blocks:
        await interaction.followup.send(block, ephemeral=True)


async def _send_paginated_embeds(
    interaction: discord.Interaction,
    title: str,
    color: int,
    fields: list[tuple[str, str]],
    footer: str | None = None,
    timestamp=None,
) -> None:
    """Split (name, value) fields across as many embeds as needed (<=25 fields
    and a safe char budget each) and send each as an ephemeral follow-up.
    Interaction must be deferred."""

    def _new_embed(first: bool) -> discord.Embed:
        em = discord.Embed(title=title if first else f"{title}（續）", color=color)
        if timestamp is not None:
            em.timestamp = timestamp
        return em

    embeds: list[discord.Embed] = []
    current = _new_embed(True)
    current_chars = len(current.title or "")
    for name, value in fields:
        name = name[:256]
        value = value[:1024]
        cost = len(name) + len(value)
        if len(current.fields) >= 25 or current_chars + cost > _EMBED_CHAR_BUDGET:
            embeds.append(current)
            current = _new_embed(False)
            current_chars = len(current.title or "")
        current.add_field(name=name, value=value, inline=False)
        current_chars += cost
    embeds.append(current)
    if footer:
        embeds[-1].set_footer(text=footer)
    for em in embeds:
        await interaction.followup.send(embed=em, ephemeral=True)


def _iter_leaf_commands():
    for command in bot.tree.walk_commands():
        if getattr(command, "parent", None) is not None:
            continue
        if command.name == "help":
            continue
        yield command


def _is_admin_command(command):
    return (command.description or "").startswith("[管理員]")


@bot.tree.command(name="help", description="查看所有可用指令")
async def help_command(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    is_admin = interaction.user.id in ADMIN_USER_IDS
    commands = sorted(_iter_leaf_commands(), key=lambda command: command.name)
    normal_commands = [
        command for command in commands if not _is_admin_command(command)
    ]
    admin_commands = [command for command in commands if _is_admin_command(command)]

    sections = []
    if normal_commands:
        sections.append(
            "一般指令：\n"
            + "\n".join(
                f"/{command.name} - {command.description or '無描述'}"
                for command in normal_commands
            )
        )
    if is_admin and admin_commands:
        sections.append(
            "管理員指令：\n"
            + "\n".join(
                f"/{command.name} - {command.description or '無描述'}"
                for command in admin_commands
            )
        )

    if sections:
        msg = "\n\n".join(sections)
    else:
        msg = "目前沒有可用指令。"

    embed = discord.Embed(
        title="📖 指令列表",
        description=msg,
        color=0x3498DB,
        timestamp=interaction.created_at,
    )

    try:
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as e:
        logger.exception(
            "Error sending help command list to user %s(%d): %s",
            interaction.user,
            interaction.user.id,
            e,
        )


@bot.tree.command(name="notify_cooldown", description="設定相同關鍵字通知的冷卻時間")
@app_commands.describe(seconds="冷卻時間（秒）")
async def notify_cooldown(interaction: discord.Interaction, seconds: int):
    await interaction.response.defer(ephemeral=True)

    if seconds < 0:
        try:
            await interaction.followup.send("秒數不能為負數！", ephemeral=True)
        except Exception as e:
            logger.exception(
                "Error sending cooldown error message to user %s(%d): %s",
                interaction.user,
                interaction.user.id,
                e,
            )
        return

    uid = interaction.user.id
    conn = sqlite3.connect(bot.db_path)
    conn.execute(
        """
        INSERT INTO user_settings (user_id, seconds)
        VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET seconds = excluded.seconds
        """,
        (uid, seconds),
    )
    conn.commit()
    conn.close()

    bot.cooldown_settings[uid] = seconds

    try:
        await interaction.followup.send(
            f"✅ 冷卻時間已設定為 `{seconds}` 秒。", ephemeral=True
        )
    except Exception as e:
        logger.exception(
            "Error sending cooldown confirmation to user %s(%d): %s",
            interaction.user,
            uid,
            e,
        )

    logger.info(
        "User %s(%d) set cooldown to %d seconds", interaction.user, uid, seconds
    )


@bot.tree.command(name="notify_add", description="訂閱關鍵字通知")
@app_commands.describe(keyword="要訂閱的關鍵字（用 , 分隔）")
async def notify_add(interaction: discord.Interaction, keyword: str):
    await interaction.response.defer(ephemeral=True)

    keywords = keyword.lower().strip().split(",")
    uid = interaction.user.id
    permission_verified = bot.has_permission_verified(uid)

    if not permission_verified:
        if not await bot.can_send_permission_test_message(interaction):
            logger.warning(
                "User %s(%d) failed permission verification", interaction.user, uid
            )
            return

        conn = sqlite3.connect(bot.db_path)
        original_seconds = bot.cooldown_settings.get(uid, DEFAULT_COOLDOWN)
        conn.execute(
            """
            INSERT INTO user_settings (user_id, permission_verified, seconds)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET permission_verified = excluded.permission_verified, seconds = excluded.seconds
            """,
            (uid, 1, original_seconds),
        )
        conn.commit()
        conn.close()

    conn = sqlite3.connect(bot.db_path)

    for kw in keywords:
        kw = kw.strip()
        if len(kw) == 0:
            continue

        res = conn.execute(
            "SELECT 1 FROM user_keywords WHERE user_id = ? AND keyword = ?", (uid, kw)
        ).fetchone()
        if res is not None:
            continue

        conn.execute("INSERT INTO user_keywords VALUES (?, ?)", (uid, kw))

    conn.commit()
    conn.close()

    if uid not in bot.keyword_cache:
        bot.keyword_cache[uid] = []
    for kw in keywords:
        if kw not in bot.keyword_cache[uid]:
            bot.keyword_cache[uid].append(kw)

    try:
        await interaction.followup.send(f"✅ 已訂閱：`{keyword}`", ephemeral=True)
    except Exception as e:
        logger.exception(
            "Error sending subscription confirmation to user %s(%d): %s",
            interaction.user,
            uid,
            e,
        )

    logger.info(
        "User %s(%d) is subscribing to keyword: %s", interaction.user, uid, keyword
    )


@bot.tree.command(name="notify_list", description="查看所有訂閱關鍵字")
async def notify_list(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    conn = sqlite3.connect(bot.db_path)
    res = conn.execute(
        "SELECT keyword FROM user_keywords WHERE user_id = ?", (interaction.user.id,)
    )
    rows = res.fetchall()
    keywords = [r[0] for r in rows]
    msg = (
        "你訂閱的關鍵字：\n" + "\n".join(f"- {k}" for k in keywords)
        if keywords
        else "你還沒有訂閱任何關鍵字。"
    )

    try:
        await interaction.followup.send(msg, ephemeral=True)
    except Exception as e:
        logger.exception(
            "Error sending keyword list to user %s(%d): %s",
            interaction.user,
            interaction.user.id,
            e,
        )

    logger.info(
        "User %s(%d) requested their keyword list",
        interaction.user,
        interaction.user.id,
    )


@bot.tree.command(name="notify_remove", description="取消訂閱關鍵字通知")
@app_commands.describe(keyword="要取消訂閱的關鍵字（用 , 分隔）")
async def notify_remove(interaction: discord.Interaction, keyword: str):
    await interaction.response.defer(ephemeral=True)

    keywords = keyword.lower().strip().split(",")
    uid = interaction.user.id

    conn = sqlite3.connect(bot.db_path)
    for kw in keywords:
        kw = kw.strip()
        if len(kw) == 0:
            continue

        res = conn.execute(
            "SELECT 1 FROM user_keywords WHERE user_id = ? AND keyword = ?", (uid, kw)
        ).fetchone()

        if res is None:
            continue

        conn.execute(
            "DELETE FROM user_keywords WHERE user_id = ? AND keyword = ?", (uid, kw)
        )

        if uid in bot.keyword_cache and kw in bot.keyword_cache[uid]:
            bot.keyword_cache[uid].remove(kw)
    conn.commit()
    conn.close()

    try:
        await interaction.followup.send(f"✅ 已取消訂閱：`{keyword}`", ephemeral=True)
    except Exception as e:
        logger.exception(
            "Error sending unsubscription confirmation to user %s(%d): %s",
            interaction.user,
            uid,
            e,
        )

    logger.info(
        "User %s(%d) is unsubscribing from keyword: %s", interaction.user, uid, keyword
    )


@bot.tree.command(name="emoji_stats", description="查看你最常使用的表情符號與次數")
@app_commands.describe(publish="是否將結果公開（預設 False，僅自己可見）")
async def emoji_stats(interaction: discord.Interaction, publish: bool = False):
    await interaction.response.defer(ephemeral=(not publish))

    uid = interaction.user.id
    conn = sqlite3.connect(bot.db_path)
    rows = conn.execute(
        """
        SELECT emoji, SUM(count) AS total
        FROM emoji_usage
        WHERE user_id = ?
        GROUP BY emoji
        ORDER BY total DESC
        LIMIT 10
        """,
        (uid,),
    ).fetchall()
    total_count = conn.execute(
        "SELECT COALESCE(SUM(count), 0) FROM emoji_usage WHERE user_id = ?",
        (uid,),
    ).fetchone()[0]
    conn.close()

    if not rows:
        try:
            await interaction.followup.send(
                "📊 你還沒有使用過任何表情符號！", ephemeral=(not publish)
            )
        except Exception as e:
            logger.exception(
                "Error sending emoji stats to user %s(%d): %s",
                interaction.user,
                uid,
                e,
            )
        return

    favorite_emoji, favorite_count = rows[0]
    description = ""
    for i, (emoji_str, count) in enumerate(rows, 1):
        description += f"{i}. {emoji_str} - {count} 次\n"

    embed = discord.Embed(
        title="📊 你的表情符號使用排行榜",
        description=description,
        color=0x3498DB,
        timestamp=interaction.created_at,
    )
    embed.add_field(
        name="⭐ 你最愛的表情符號",
        value=f"{favorite_emoji}（{favorite_count} 次）",
        inline=False,
    )
    embed.set_footer(text=f"總共使用 {total_count} 個表情符號")

    try:
        await interaction.followup.send(embed=embed, ephemeral=(not publish))
    except Exception as e:
        logger.exception(
            "Error sending emoji stats to user %s(%d): %s",
            interaction.user,
            uid,
            e,
        )

    logger.info(
        "User %s(%d) requested their emoji statistics",
        interaction.user,
        uid,
    )


@bot.tree.command(
    name="emoji_rank", description="[管理員] 查看伺服器表情符號使用排行榜"
)
@app_commands.describe(
    top="顯示前幾名（1-25，預設 10）",
    by_user="改為顯示使用表情符號最多的成員排行（預設 False，顯示表情符號排行）",
    publish="是否將結果公開（預設 False，僅自己可見）",
)
async def emoji_rank(
    interaction: discord.Interaction,
    top: int = 10,
    by_user: bool = False,
    publish: bool = False,
):
    # Admin only
    if interaction.user.id not in ADMIN_USER_IDS:
        try:
            await interaction.response.send_message(
                "❌ 此命令僅限管理員使用！", ephemeral=True
            )
        except Exception as e:
            logger.exception(
                "Error sending admin check message to user %s(%d): %s",
                interaction.user,
                interaction.user.id,
                e,
            )
        return

    await interaction.response.defer(ephemeral=(not publish))

    if not interaction.guild:
        try:
            await interaction.followup.send(
                "❌ 此命令只能在伺服器中使用！", ephemeral=True
            )
        except Exception as e:
            logger.exception(
                "Error sending guild-only error to user %s(%d): %s",
                interaction.user,
                interaction.user.id,
                e,
            )
        return

    top = max(1, min(top, 25))
    server_id = interaction.guild.id
    conn = sqlite3.connect(bot.db_path)
    if by_user:
        rows = conn.execute(
            """
            WITH user_totals AS (
                SELECT user_id, SUM(count) AS total_count
                FROM emoji_usage
                WHERE server_id = ?
                GROUP BY user_id
            ),
            emoji_totals AS (
                SELECT user_id, emoji, SUM(count) AS emoji_count
                FROM emoji_usage
                WHERE server_id = ?
                GROUP BY user_id, emoji
            ),
            ranked_emojis AS (
                SELECT user_id, emoji, emoji_count,
                       ROW_NUMBER() OVER (
                           PARTITION BY user_id
                           ORDER BY emoji_count DESC, emoji
                       ) AS rn
                FROM emoji_totals
            )
            SELECT u.user_id, u.total_count, t.emoji
            FROM user_totals u
            LEFT JOIN ranked_emojis t
              ON t.user_id = u.user_id
             AND t.rn = 1
            ORDER BY u.total_count DESC
            LIMIT ?
            """,
            (server_id, server_id, top),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT emoji, SUM(count) AS total_count
            FROM emoji_usage
            WHERE server_id = ?
            GROUP BY emoji
            ORDER BY total_count DESC, emoji
            LIMIT ?
            """,
            (server_id, top),
        ).fetchall()
    conn.close()

    if not rows:
        try:
            await interaction.followup.send(
                "📊 這個伺服器還沒有表情符號使用記錄！", ephemeral=True
            )
        except Exception as e:
            logger.exception(
                "Error sending emoji rank to user %s(%d): %s",
                interaction.user,
                interaction.user.id,
                e,
            )
        return

    if by_user:
        description = ""
        for i, (user_id, count, top_emoji) in enumerate(rows, 1):
            member = interaction.guild.get_member(user_id)
            name = member.display_name if member else f"<@{user_id}>"
            emoji_suffix = f"，最常用：{top_emoji}" if top_emoji else ""
            description += f"{i}. {name} - {count} 次{emoji_suffix}\n"
        embed = discord.Embed(
            title=f"🏆 {interaction.guild.name} 表情符號使用者排行榜",
            description=description,
            color=0xE67E22,
            timestamp=interaction.created_at,
        )
        embed.set_footer(text="依每位成員使用表情符號的總次數排序")
    else:
        description = ""
        total_count = 0
        for i, (emoji_str, count) in enumerate(rows, 1):
            description += f"{i}. {emoji_str} - {count} 次\n"
            total_count += count
        embed = discord.Embed(
            title=f"📊 {interaction.guild.name} 表情符號使用排行榜",
            description=description,
            color=0x9B59B6,
            timestamp=interaction.created_at,
        )
        embed.set_footer(text=f"前 {len(rows)} 名共使用 {total_count} 個表情符號")

    try:
        await interaction.followup.send(embed=embed, ephemeral=(not publish))
    except Exception as e:
        logger.exception(
            "Error sending emoji rank to user %s(%d): %s",
            interaction.user,
            interaction.user.id,
            e,
        )

    logger.info(
        "Admin %s(%d) requested emoji rank (by_user=%s, top=%d) for guild %s(%d)",
        interaction.user,
        interaction.user.id,
        by_user,
        top,
        interaction.guild.name,
        interaction.guild.id,
    )


@bot.tree.command(
    name="emoji_received_stats",
    description="查看你收到最多的表情回應（reaction）與次數",
)
@app_commands.describe(
    publish="是否將結果公開（預設 False，僅自己可見）",
)
async def emoji_received_stats(interaction: discord.Interaction, publish: bool = False):
    await interaction.response.defer(ephemeral=(not publish))

    uid = interaction.user.id
    conn = sqlite3.connect(bot.db_path)
    # received_user_id = me: reactions others left on my messages.
    # user_id != me: exclude my own reactions on my own messages.
    rows = conn.execute(
        """
        SELECT emoji, SUM(count) AS total
        FROM emoji_usage
        WHERE received_user_id = ?
          AND user_id != ?
        GROUP BY emoji
        ORDER BY total DESC
        LIMIT 10
        """,
        (uid, uid),
    ).fetchall()
    total_count = conn.execute(
        "SELECT COALESCE(SUM(count), 0) FROM emoji_usage WHERE received_user_id = ? AND user_id != ?",
        (uid, uid),
    ).fetchone()[0]
    conn.close()

    if not rows:
        try:
            await interaction.followup.send(
                "📊 你還沒有收到任何表情回應！", ephemeral=(not publish)
            )
        except Exception as e:
            logger.exception(
                "Error sending emoji received stats to user %s(%d): %s",
                interaction.user,
                uid,
                e,
            )
        return

    favorite_emoji, favorite_count = rows[0]
    description = ""
    for i, (emoji_str, count) in enumerate(rows, 1):
        description += f"{i}. {emoji_str} - {count} 次\n"

    embed = discord.Embed(
        title="💝 你收到的表情回應排行榜",
        description=description,
        color=0xE91E63,
        timestamp=interaction.created_at,
    )
    embed.add_field(
        name="⭐ 你最常收到的表情符號",
        value=f"{favorite_emoji}（{favorite_count} 次）",
        inline=False,
    )
    embed.set_footer(text=f"總共收到 {total_count} 個表情回應")

    try:
        await interaction.followup.send(embed=embed, ephemeral=(not publish))
    except Exception as e:
        logger.exception(
            "Error sending emoji received stats to user %s(%d): %s",
            interaction.user,
            uid,
            e,
        )

    logger.info(
        "User %s(%d) requested their received emoji statistics",
        interaction.user,
        uid,
    )


@bot.tree.command(
    name="emoji_received_rank",
    description="[管理員] 查看本伺服器收到最多表情回應（reaction）的成員排行榜",
)
@app_commands.describe(
    top="顯示前幾名（1-25，預設 10）",
    publish="是否將結果公開（預設 False，僅自己可見）",
)
async def emoji_received_rank(
    interaction: discord.Interaction, top: int = 10, publish: bool = False
):
    # Admin only
    if interaction.user.id not in ADMIN_USER_IDS:
        try:
            await interaction.response.send_message(
                "❌ 此命令僅限管理員使用！", ephemeral=True
            )
        except Exception as e:
            logger.exception(
                "Error sending admin check message to user %s(%d): %s",
                interaction.user,
                interaction.user.id,
                e,
            )
        return

    await interaction.response.defer(ephemeral=(not publish))

    if not interaction.guild:
        try:
            await interaction.followup.send(
                "❌ 此命令只能在伺服器中使用！", ephemeral=True
            )
        except Exception as e:
            logger.exception(
                "Error sending guild-only error to user %s(%d): %s",
                interaction.user,
                interaction.user.id,
                e,
            )
        return

    top = max(1, min(top, 25))
    server_id = interaction.guild.id

    conn = sqlite3.connect(bot.db_path)
    # received_user_id != 0 keeps reaction rows only (message content stores 0);
    # received_user_id != user_id ignores reactions on one's own message.
    rows = conn.execute(
        """
        WITH user_totals AS (
                SELECT received_user_id AS user_id, SUM(count) AS total_count
                FROM emoji_usage
                WHERE server_id = ?
                    AND received_user_id != 0
                    AND received_user_id != user_id
                GROUP BY received_user_id
        ),
        emoji_totals AS (
                SELECT received_user_id AS user_id, emoji, SUM(count) AS emoji_count
                FROM emoji_usage
                WHERE server_id = ?
                    AND received_user_id != 0
                    AND received_user_id != user_id
                GROUP BY received_user_id, emoji
        ),
        ranked_emojis AS (
                SELECT user_id, emoji, emoji_count,
                                ROW_NUMBER() OVER (
                                        PARTITION BY user_id
                                        ORDER BY emoji_count DESC, emoji
                                ) AS rn
                FROM emoji_totals
        )
        SELECT u.user_id, u.total_count, t.emoji
        FROM user_totals u
        LEFT JOIN ranked_emojis t
            ON t.user_id = u.user_id
            AND t.rn = 1
        ORDER BY u.total_count DESC
        LIMIT ?
        """,
        (server_id, server_id, top),
    ).fetchall()
    conn.close()

    if not rows:
        try:
            await interaction.followup.send(
                "📊 這個伺服器還沒有任何表情回應記錄！", ephemeral=(not publish)
            )
        except Exception as e:
            logger.exception(
                "Error sending emoji received rank to user %s(%d): %s",
                interaction.user,
                interaction.user.id,
                e,
            )
        return

    description = ""
    total_count = 0
    for i, (received_user_id, count, top_emoji) in enumerate(rows, 1):
        member = interaction.guild.get_member(received_user_id)
        name = member.display_name if member else f"<@{received_user_id}>"
        emoji_suffix = f"，最常收：{top_emoji}" if top_emoji else ""
        description += f"{i}. {name} - {count} 次{emoji_suffix}\n"
        total_count += count

    embed = discord.Embed(
        title=f"💝 {interaction.guild.name} 收到最多表情回應的成員",
        description=description,
        color=0xE91E63,
        timestamp=interaction.created_at,
    )
    embed.set_footer(text=f"前 {len(rows)} 名共收到 {total_count} 個表情回應")

    try:
        await interaction.followup.send(embed=embed, ephemeral=(not publish))
    except Exception as e:
        logger.exception(
            "Error sending emoji received rank to user %s(%d): %s",
            interaction.user,
            interaction.user.id,
            e,
        )

    logger.info(
        "Admin %s(%d) requested emoji received rank (top=%d) for guild %s(%d)",
        interaction.user,
        interaction.user.id,
        top,
        interaction.guild.name,
        interaction.guild.id,
    )


@bot.tree.command(
    name="verify_membership",
    description="連結 YouTube 帳號以驗證頻道會員資格並取得會員身分組",
)
async def verify_membership(interaction: discord.Interaction):
    if not bot.membership_enabled:
        await interaction.response.send_message(
            "❌ 此伺服器尚未啟用 YouTube 會員驗證功能。", ephemeral=True
        )
        return

    url = bot.build_oauth_url(interaction.user.id)
    embed = discord.Embed(
        title="🔗 YouTube 會員驗證",
        description=(
            "**步驟 1／2：連結 Google 帳號**\n"
            "點擊下方連結，使用你的 Google 帳號授權。\n\n"
            f"**[點此開始授權]({url})**\n\n"
            "**步驟 2／2**：授權完成後，用 `/membership_link` 選擇你要驗證的會員頻道。"
            "Bot 只會驗證你選擇的頻道並給予對應身分組（不會逐一檢查全部頻道）。\n\n"
            "⚠️ 此連結僅限你本人使用、15 分鐘內有效，請勿分享。"
        ),
        color=0xE74C3C,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)
    logger.info(
        "User %s(%d) started membership verification",
        interaction.user,
        interaction.user.id,
    )


def _channel_choice_label(guild: discord.Guild, yt_channel_id: str, role_id: int) -> str:
    """Human label for a mapped channel: the role name (what members recognize),
    falling back to the channel id."""
    role = guild.get_role(role_id) if role_id else None
    return role.name if role else yt_channel_id


async def _mapped_channel_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Autocomplete over the guild's mapped channels (value = channel id)."""
    guild = interaction.guild
    if guild is None:
        return []
    current = (current or "").lower()
    choices: list[app_commands.Choice[str]] = []
    for ch, role_id in bot.guild_channel_mappings(guild.id):
        label = _channel_choice_label(guild, ch, role_id)
        if current and current not in label.lower() and current not in ch.lower():
            continue
        choices.append(app_commands.Choice(name=label[:100], value=ch))
        if len(choices) >= 25:
            break
    return choices


async def _selected_channel_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Autocomplete over the channels the caller has opted into (value = id)."""
    guild = interaction.guild
    if guild is None:
        return []
    current = (current or "").lower()
    selected = bot.get_user_selections(interaction.user.id, guild.id)
    choices: list[app_commands.Choice[str]] = []
    for ch in sorted(selected):
        role_id = bot.get_channel_role(guild.id, ch)
        label = _channel_choice_label(guild, ch, role_id)
        if current and current not in label.lower() and current not in ch.lower():
            continue
        choices.append(app_commands.Choice(name=label[:100], value=ch))
        if len(choices) >= 25:
            break
    return choices


@bot.tree.command(
    name="membership_link",
    description="選擇你要驗證的 YouTube 會員頻道並取得對應身分組",
)
@app_commands.describe(channel="開始輸入以搜尋本伺服器可驗證的會員頻道")
@app_commands.autocomplete(channel=_mapped_channel_autocomplete)
async def membership_link(interaction: discord.Interaction, channel: str):
    if not bot.membership_enabled:
        await interaction.response.send_message(
            "❌ 此伺服器尚未啟用 YouTube 會員驗證功能。", ephemeral=True
        )
        return
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ 請在伺服器中使用此指令。", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    channel = channel.strip()
    role_id = bot.get_channel_role(interaction.guild.id, channel)
    if role_id is None:
        await interaction.followup.send(
            "找不到此頻道的對應（請從選單挑選；若清單是空的，請管理員先用 "
            "`/membership_add` 設定）。",
            ephemeral=True,
        )
        return
    if not bot.get_membership_row(interaction.user.id):
        await interaction.followup.send(
            "請先用 `/verify_membership` 連結你的 YouTube 帳號，再選擇頻道。",
            ephemeral=True,
        )
        return

    role = interaction.guild.get_role(role_id)
    role_name = role.name if role else f"@{role_id}"

    # Opt in, then verify just this one channel (1 quota unit for a member).
    bot.add_user_selection(interaction.user.id, interaction.guild.id, channel)
    is_member = await bot.verify_single_channel(
        interaction.user.id, interaction.guild.id, channel, role_id
    )
    if is_member is True:
        msg = f"✅ 已確認你是會員，已授予 {role_name}，之後會定期自動維持。"
    elif is_member is False:
        # Not a member — don't keep probing this channel for them.
        bot.remove_user_selection(interaction.user.id, interaction.guild.id, channel)
        msg = (
            f"❌ 未偵測到你是此頻道的會員，未授予 {role_name}。\n"
            "請確認你是用「有付費會員的那個 Google 帳號」登入，然後重試。"
        )
    else:
        msg = (
            f"⚠️ 目前無法確認此頻道的會員資格，已加入你的驗證清單（{role_name}），"
            "稍後會自動重試。"
        )
    await interaction.followup.send(msg, ephemeral=True)
    logger.info(
        "User %s(%d) linked channel %s in guild %s -> %s",
        interaction.user,
        interaction.user.id,
        channel,
        interaction.guild.id,
        is_member,
    )


@bot.tree.command(
    name="membership_unlink_channel",
    description="從你的驗證清單移除某個頻道並移除對應身分組",
)
@app_commands.describe(channel="要移除的頻道（開始輸入以搜尋你已選擇的頻道）")
@app_commands.autocomplete(channel=_selected_channel_autocomplete)
async def membership_unlink_channel(interaction: discord.Interaction, channel: str):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ 請在伺服器中使用此指令。", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    channel = channel.strip()
    removed = bot.remove_user_selection(
        interaction.user.id, interaction.guild.id, channel
    )
    role_id = bot.get_channel_role(interaction.guild.id, channel)
    if role_id is not None:
        await bot.apply_member_role(
            interaction.user.id, interaction.guild.id, role_id, False
        )
    if removed:
        await interaction.followup.send(
            f"✅ 已從你的驗證清單移除 `{channel}` 並移除對應身分組。", ephemeral=True
        )
    else:
        await interaction.followup.send(
            f"你的驗證清單中沒有 `{channel}`。", ephemeral=True
        )
    logger.info(
        "User %s(%d) unlinked channel %s in guild %s",
        interaction.user,
        interaction.user.id,
        channel,
        interaction.guild.id,
    )


@bot.tree.command(name="membership_status", description="查看你的 YouTube 會員驗證狀態")
async def membership_status(interaction: discord.Interaction):
    if not bot.membership_enabled:
        await interaction.response.send_message(
            "❌ 此伺服器尚未啟用 YouTube 會員驗證功能。", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    row = bot.get_membership_row(interaction.user.id)
    if not row:
        await interaction.followup.send(
            "你尚未連結 YouTube 帳號，請使用 `/verify_membership`。", ephemeral=True
        )
        return

    _, _yt_channel_id, _, last_checked, _title = row
    checked = f"<t:{last_checked}:R>" if last_checked else "尚未檢查"

    guild = interaction.guild
    if guild is None:
        await interaction.followup.send(
            "請在伺服器中使用此指令以查看該伺服器的驗證狀態。", ephemeral=True
        )
        return

    member = guild.get_member(interaction.user.id)
    if member is None:
        try:
            member = await guild.fetch_member(interaction.user.id)
        except Exception:
            member = None

    # Show the channels the member opted into via /membership_link. For members
    # who linked before opt-in existed, fall back to the mapped roles they
    # currently hold so their status still shows something meaningful.
    selected = bot.get_user_selections(interaction.user.id, guild.id)
    if not selected and member is not None:
        selected = {
            ch
            for ch, role_id in bot.guild_channel_mappings(guild.id)
            if any(r.id == role_id for r in member.roles)
        }
    if not selected:
        await interaction.followup.send(
            "你尚未選擇任何要驗證的頻道。請用 `/membership_link` 選擇你有付費會員的頻道。\n"
            f"最後檢查：{checked}",
            ephemeral=True,
        )
        return

    lines = []
    for ch in sorted(selected):
        role_id = bot.get_channel_role(guild.id, ch)
        role = guild.get_role(role_id) if role_id is not None else None
        has_role = (
            member is not None
            and role_id is not None
            and any(r.id == role_id for r in member.roles)
        )
        if role is not None:
            role_name = role.name
        elif role_id is not None:
            role_name = f"@{role_id}"
        else:
            role_name = "（對應已被移除）"
        lines.append(f"{'✅' if has_role else '❌'} {role_name}（`{ch}`）")

    await _send_paginated_lines(
        interaction,
        "你在本伺服器已選擇驗證的頻道與狀態：",
        lines,
        footer=f"最後檢查：{checked}",
    )


@bot.tree.command(
    name="membership_unlink", description="解除 YouTube 帳號連結並移除會員身分組"
)
async def membership_unlink(interaction: discord.Interaction):
    if not bot.membership_enabled:
        await interaction.response.send_message(
            "❌ 此伺服器尚未啟用 YouTube 會員驗證功能。", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    removed = await bot.unlink_membership(interaction.user.id)
    if removed:
        await interaction.followup.send(
            "✅ 已解除連結並撤銷授權，會員身分組已移除。", ephemeral=True
        )
    else:
        await interaction.followup.send("你尚未連結任何 YouTube 帳號。", ephemeral=True)
    logger.info(
        "User %s(%d) unlinked membership", interaction.user, interaction.user.id
    )


@bot.tree.command(
    name="membership_recheck",
    description="[管理員] 立即重新驗證所有已連結成員的會員資格",
)
async def membership_recheck(interaction: discord.Interaction):
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(
            "❌ 此命令僅限管理員使用！", ephemeral=True
        )
        return
    if not bot.membership_enabled:
        await interaction.response.send_message(
            "❌ 此伺服器尚未啟用 YouTube 會員驗證功能。", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    bot.loop.create_task(bot.membership_recheck_all())
    await interaction.followup.send(
        "🔄 已在背景開始重新驗證所有已連結成員。", ephemeral=True
    )
    logger.info(
        "Admin %s(%d) triggered membership recheck",
        interaction.user,
        interaction.user.id,
    )


@bot.tree.command(
    name="membership_add",
    description="[管理員] 新增／更新 YouTube 頻道與會員身分組的對應",
)
@app_commands.describe(
    channel_id="YouTube 頻道 ID（UC 開頭）",
    role="驗證通過後要授予的身分組",
)
async def membership_add(
    interaction: discord.Interaction, channel_id: str, role: discord.Role
):
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(
            "❌ 此命令僅限管理員使用！", ephemeral=True
        )
        return
    if not bot.membership_enabled:
        await interaction.response.send_message(
            "❌ 此伺服器尚未啟用 YouTube 會員驗證功能。", ephemeral=True
        )
        return

    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ 請在伺服器中使用此指令。", ephemeral=True
        )
        return

    channel_id = channel_id.strip()
    if not channel_id.startswith("UC") or len(channel_id) < 20:
        await interaction.response.send_message(
            "❌ 頻道 ID 格式錯誤，需為 `UC` 開頭的頻道 ID。", ephemeral=True
        )
        return
    if role.guild.id != interaction.guild.id:
        await interaction.response.send_message(
            "❌ 該身分組不屬於這個伺服器。", ephemeral=True
        )
        return
    if role.is_default() or role.managed:
        await interaction.response.send_message(
            "❌ 不能使用 @everyone 或由整合管理的身分組。", ephemeral=True
        )
        return

    bot.add_membership_channel(
        interaction.guild.id, channel_id, role.id, interaction.user.id
    )
    await interaction.response.send_message(
        f"✅ 已在本伺服器設定：`{channel_id}` → {role.mention}\n"
        "新設定會在下次自動重新驗證時套用，或使用 `/membership_recheck` 立即套用。",
        ephemeral=True,
    )
    logger.info(
        "Admin %s(%d) mapped channel %s -> role %d",
        interaction.user,
        interaction.user.id,
        channel_id,
        role.id,
    )


@bot.tree.command(
    name="membership_remove",
    description="[管理員] 移除 YouTube 頻道與會員身分組的對應",
)
@app_commands.describe(channel_id="要移除的 YouTube 頻道 ID（UC 開頭）")
async def membership_remove(interaction: discord.Interaction, channel_id: str):
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(
            "❌ 此命令僅限管理員使用！", ephemeral=True
        )
        return
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ 請在伺服器中使用此指令。", ephemeral=True
        )
        return

    removed = bot.remove_membership_channel(interaction.guild.id, channel_id.strip())
    if removed:
        await interaction.response.send_message(
            f"✅ 已移除本伺服器頻道 `{channel_id.strip()}` 的對應。"
            "（現有成員的身分組會在下次重新驗證時同步。）",
            ephemeral=True,
        )
        logger.info(
            "Admin %s(%d) removed channel mapping %s",
            interaction.user,
            interaction.user.id,
            channel_id.strip(),
        )
    else:
        await interaction.response.send_message(
            f"找不到頻道 `{channel_id.strip()}` 的對應。", ephemeral=True
        )


@bot.tree.command(
    name="membership_list", description="[管理員] 列出所有 YouTube 頻道與身分組對應"
)
async def membership_list(interaction: discord.Interaction):
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(
            "❌ 此命令僅限管理員使用！", ephemeral=True
        )
        return
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ 請在伺服器中使用此指令。", ephemeral=True
        )
        return

    guild = interaction.guild
    mappings = [
        (ch, role_id)
        for gid, ch, role_id in bot.membership_channel_map
        if gid == guild.id
    ]
    if not mappings:
        await interaction.response.send_message(
            "本伺服器尚未設定任何頻道對應，使用 `/membership_add` 新增。",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True)
    lines = []
    for ch, role_id in mappings:
        role = guild.get_role(role_id)
        lines.append(f"- `{ch}` → {role.mention if role else f'@{role_id}（找不到）'}")
    await _send_paginated_lines(
        interaction, "目前的會員驗證頻道對應：", lines
    )


@bot.tree.command(
    name="membership_account",
    description="查看你目前連結的 YouTube 帳號",
)
async def membership_account(interaction: discord.Interaction):
    if not bot.membership_enabled:
        await interaction.response.send_message(
            "❌ 此伺服器尚未啟用 YouTube 會員驗證功能。", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    row = bot.get_membership_row(interaction.user.id)
    if not row:
        await interaction.followup.send(
            "你尚未連結 YouTube 帳號，請使用 `/verify_membership`。", ephemeral=True
        )
        return

    _, yt_channel_id, _, last_checked, yt_channel_title = row
    checked = f"<t:{last_checked}:R>" if last_checked else "尚未檢查"

    # Look up the channel name with the member's own OAuth authorization
    # (not a shared API key) and cache it, if we don't already have it.
    if yt_channel_id and not yt_channel_title:
        try:
            yt_channel_title = await bot.refresh_channel_title(interaction.user.id)
        except Exception:
            logger.debug("Failed to refresh channel title", exc_info=True)

    if yt_channel_id:
        url = f"https://www.youtube.com/channel/{yt_channel_id}"
        display = yt_channel_title or yt_channel_id
        description = (
            f"目前連結的 YouTube 頻道：\n[{display}]({url})\n"
            f"頻道 ID：`{yt_channel_id}`\n"
            f"最後檢查：{checked}"
        )
    else:
        description = (
            "已連結你的 YouTube 帳號，但沒有取得頻道資訊"
            "（授權時可能未包含頻道資訊）。\n"
            f"最後檢查：{checked}"
        )

    embed = discord.Embed(
        title="🔗 已連結的 YouTube 帳號",
        description=description,
        color=0xE74C3C,
    )
    embed.set_footer(
        text="使用 /verify_membership 重新連結，/membership_unlink 解除連結"
    )
    await interaction.followup.send(embed=embed, ephemeral=True)
    logger.info(
        "User %s(%d) viewed their linked YouTube account",
        interaction.user,
        interaction.user.id,
    )


@bot.tree.command(
    name="membership_role_list",
    description="[管理員] 列出本伺服器各會員身分組目前持有的成員",
)
async def membership_role_list(interaction: discord.Interaction):
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(
            "❌ 此命令僅限管理員使用！", ephemeral=True
        )
        return
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ 請在伺服器中使用此指令。", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    mappings = [
        (ch, role_id)
        for gid, ch, role_id in bot.membership_channel_map
        if gid == guild.id
    ]
    if not mappings:
        await interaction.followup.send(
            "本伺服器尚未設定任何頻道對應，使用 `/membership_add` 新增。",
            ephemeral=True,
        )
        return

    # Annotate each holder with their linked YouTube channel (name if known).
    linked = {
        uid: (yt, title) for uid, yt, _enc, _last, title in bot._all_membership_rows()
    }

    fields: list[tuple[str, str]] = []
    total = 0
    for ch, role_id in mappings:
        role = guild.get_role(role_id)
        if role is None:
            fields.append((f"`{ch}`", f"@{role_id}（找不到身分組）"))
            continue

        holders = role.members  # requires the member cache (warmed on_ready)
        total += len(holders)
        if holders:
            lines = []
            for member in holders[:20]:
                info = linked.get(member.id)
                if info:
                    yt_id, yt_title = info
                    label = yt_title or yt_id or "已連結"
                    suffix = f"（{label}）"
                else:
                    suffix = "（未連結）"
                lines.append(f"• {member.mention} {suffix}")
            if len(holders) > 20:
                lines.append(f"…以及其他 {len(holders) - 20} 位")
            value = "\n".join(lines)
        else:
            value = "（目前沒有成員持有此身分組）"

        fields.append((f"{role.name} ← `{ch}`（{len(holders)} 人）", value))

    await _send_paginated_embeds(
        interaction,
        f"🎫 {guild.name} 會員身分組名單",
        0x3498DB,
        fields,
        footer=f"共 {total} 個身分組持有記錄（依實際 Discord 身分組計算）",
        timestamp=interaction.created_at,
    )
    logger.info(
        "Admin %s(%d) listed membership role holders for guild %s(%d)",
        interaction.user,
        interaction.user.id,
        guild.name,
        guild.id,
    )


@bot.tree.command(
    name="record_start",
    description="[管理員] 開始錄製 YouTube 直播",
)
@app_commands.describe(
    target="YouTube 影片網址或影片 ID（進行中的直播）",
    from_start="是否從直播開頭錄製（預設 False，從現在開始）",
)
async def record_start(
    interaction: discord.Interaction, target: str, from_start: bool = False
):
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(
            "❌ 此命令僅限管理員使用！", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    ok, message, rec = await bot.start_recording(
        target,
        from_start,
        interaction.user.id,
        interaction.guild.id if interaction.guild else None,
    )
    if not ok:
        await interaction.followup.send(
            "❌ " + (message or "無法開始錄影。"), ephemeral=True
        )
        return

    await interaction.followup.send(
        f"🔴 已開始錄製 `{rec['key']}`"
        + ("（從直播開頭）" if from_start else "（從現在開始）")
        + f"\n輸出目錄：`{RECORDING_OUTPUT_DIR}`\n"
        f"使用 `/record_list` 查看進度，`/record_stop {rec['key']}` 停止。",
        ephemeral=True,
    )
    logger.info(
        "Admin %s(%d) started recording %s (from_start=%s)",
        interaction.user,
        interaction.user.id,
        rec["key"],
        from_start,
    )


@bot.tree.command(
    name="record_stop",
    description="[管理員] 停止指定的 YouTube 直播錄影",
)
@app_commands.describe(recording_id="要停止的錄影 ID（見 /record_list）")
async def record_stop(interaction: discord.Interaction, recording_id: str):
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(
            "❌ 此命令僅限管理員使用！", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    rid = recording_id.strip()
    rec = await bot.stop_recording(rid)
    if not rec:
        await interaction.followup.send(
            f"找不到進行中的錄影 `{rid}`（用 `/record_list` 確認）。", ephemeral=True
        )
        return

    out = rec.get("output_file")
    if out and os.path.isfile(out):
        name = os.path.basename(out)
        size = os.path.getsize(out)
        options = []
        if RCLONE_REMOTE:
            options.append(f"上傳雲端並取得連結：`/record_upload {name}`")
        options.append(f"從主機錄影資料夾 `{RECORDING_OUTPUT_DIR}` 取得")
        options.append(f"刪除：`/record_delete {name}`")
        msg = (
            f"⏹️ 已停止錄影 `{rid}`。\n"
            f"檔案：`{name}`（{size / 1024 / 1024:.1f} MB）\n"
            + "\n".join(f"• {o}" for o in options)
        )
    else:
        msg = (
            f"⏹️ 已停止錄影 `{rid}`，但找不到輸出檔（可能仍在寫出）。"
            f"輸出目錄：`{RECORDING_OUTPUT_DIR}`。"
        )

    await interaction.followup.send(msg, ephemeral=True)
    logger.info(
        "Admin %s(%d) stopped recording %s", interaction.user, interaction.user.id, rid
    )


@bot.tree.command(
    name="record_files",
    description="[管理員] 列出已錄製完成的直播檔案",
)
async def record_files(interaction: discord.Interaction):
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(
            "❌ 此命令僅限管理員使用！", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    files = bot.list_saved_recordings()
    if not files:
        await interaction.followup.send(
            f"錄影資料夾 `{RECORDING_OUTPUT_DIR}` 中沒有檔案。", ephemeral=True
        )
        return

    lines = []
    for f in files[:25]:
        lines.append(
            f"• `{f['name']}` — {f['size'] / 1024 / 1024:.1f} MB · "
            f"<t:{f['mtime']}:R>"
        )
    description = "\n".join(lines)
    if len(files) > 25:
        description += f"\n…共 {len(files)} 個檔案（僅顯示前 25 個）"

    hint = "分享：`/record_upload <檔名>` · " if RCLONE_REMOTE else ""
    embed = discord.Embed(
        title="🎞️ 已錄製的直播",
        description=description[:4000],
        color=0xE74C3C,
        timestamp=interaction.created_at,
    )
    embed.set_footer(
        text=f"{hint}刪除：/record_delete <檔名> · 目錄 {RECORDING_OUTPUT_DIR}"
    )
    await interaction.followup.send(embed=embed, ephemeral=True)
    logger.info(
        "Admin %s(%d) listed %d saved recording(s)",
        interaction.user,
        interaction.user.id,
        len(files),
    )


@bot.tree.command(
    name="record_upload",
    description="[管理員] 上傳錄影檔到雲端（rclone）並在此頻道貼出連結",
)
@app_commands.describe(filename="檔名（見 /record_files）")
async def record_upload(interaction: discord.Interaction, filename: str):
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(
            "❌ 此命令僅限管理員使用！", ephemeral=True
        )
        return
    if not RCLONE_REMOTE:
        await interaction.response.send_message(
            "❌ 尚未設定雲端上傳（請設定 `RCLONE_REMOTE`，見 README）。",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True)
    path = bot.safe_recording_path(filename)
    if not path:
        await interaction.followup.send(
            f"找不到檔案 `{filename.strip()}`（用 `/record_files` 確認）。",
            ephemeral=True,
        )
        return

    name = os.path.basename(path)
    await interaction.followup.send(
        f"☁️ 開始上傳 `{name}` 到雲端，完成後會在此頻道貼出連結…", ephemeral=True
    )
    ok, link, err = await bot.upload_recording(path)
    if not ok:
        await interaction.followup.send(f"⚠️ 上傳失敗：{err}", ephemeral=True)
        return

    channel = interaction.channel
    text = f"🎥 錄影上傳完成：`{name}`" + (f"\n{link}" if link else "")
    if channel is not None:
        try:
            await channel.send(text)
        except Exception:
            logger.exception("Failed to post upload link to channel")
    await interaction.followup.send(
        (
            "✅ 已上傳並貼出連結。"
            if link
            else "✅ 已上傳（未取得公開連結，請至雲端設定分享）。"
        ),
        ephemeral=True,
    )
    logger.info(
        "Admin %s(%d) uploaded recording %s to cloud (link=%s)",
        interaction.user,
        interaction.user.id,
        name,
        bool(link),
    )


@bot.tree.command(
    name="record_delete",
    description="[管理員] 刪除錄影檔（可選擇一併從雲端刪除）",
)
@app_commands.describe(
    filename="檔名（見 /record_files）",
    from_cloud="是否同時從雲端刪除（預設 False）",
)
async def record_delete(
    interaction: discord.Interaction, filename: str, from_cloud: bool = False
):
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(
            "❌ 此命令僅限管理員使用！", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    result = await bot.delete_recording(filename, from_cloud)
    if not result.get("valid"):
        await interaction.followup.send(
            f"❌ 檔名無效或不允許：`{filename.strip()}`。", ephemeral=True
        )
        return

    name = result.get("name")
    lines = []
    if result.get("local_deleted"):
        lines.append("✅ 已從磁碟刪除")
    elif result.get("local_existed"):
        lines.append(f"⚠️ 磁碟刪除失敗：{result.get('error', '未知錯誤')}")
    else:
        lines.append("ℹ️ 磁碟上找不到此檔（可能已被自動清除）")

    cloud = result.get("cloud")
    if cloud == "ok":
        lines.append("✅ 已從雲端刪除")
    elif cloud == "no_remote":
        lines.append("⚠️ 未設定雲端（RCLONE_REMOTE），略過雲端刪除")
    elif isinstance(cloud, str) and cloud.startswith("error:"):
        lines.append(f"⚠️ 雲端刪除失敗：{cloud[len('error:'):]}")

    await interaction.followup.send(f"`{name}`\n" + "\n".join(lines), ephemeral=True)
    logger.info(
        "Admin %s(%d) deleted recording %s (from_cloud=%s, cloud=%s)",
        interaction.user,
        interaction.user.id,
        name,
        from_cloud,
        cloud,
    )


@bot.tree.command(
    name="record_list",
    description="[管理員] 列出進行中的 YouTube 直播錄影",
)
async def record_list(interaction: discord.Interaction):
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(
            "❌ 此命令僅限管理員使用！", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    recordings = bot.list_recordings()
    if not recordings:
        await interaction.followup.send("目前沒有進行中的錄影。", ephemeral=True)
        return

    lines = []
    for rec in recordings:
        started = rec.get("started_at")
        when = f"<t:{started}:R>" if started else "?"
        scope = "從開頭" if rec.get("from_start") else "從現在"
        lines.append(
            f"🔴 `{rec['key']}` — 開始於 {when}（{scope}）\n"
            f"　　{rec.get('url', '')}"
        )

    embed = discord.Embed(
        title="🔴 進行中的直播錄影",
        description="\n".join(lines)[:4000],
        color=0xE74C3C,
        timestamp=interaction.created_at,
    )
    embed.set_footer(text=f"共 {len(recordings)} 個 · 用 /record_stop <ID> 停止")
    await interaction.followup.send(embed=embed, ephemeral=True)
    logger.info(
        "Admin %s(%d) listed %d active recording(s)",
        interaction.user,
        interaction.user.id,
        len(recordings),
    )


# Spoken-language choices for /summarize and /summarize_audio, passed to the
# transcribe service (ja -> anime-whisper, others -> large-v3-turbo). "auto"
# lets whisper detect it and skips subtitles.
_SUMMARY_LANG_CHOICES = [
    app_commands.Choice(name="日文（預設）", value="ja"),
    app_commands.Choice(name="英文", value="en"),
    app_commands.Choice(name="中文", value="zh"),
    app_commands.Choice(name="韓文", value="ko"),
    app_commands.Choice(name="自動偵測", value="auto"),
]


def _lang_value(lang: app_commands.Choice[str] | None) -> str | None:
    """Choice -> ISO code for the pipeline; "auto" -> None (auto-detect)."""
    value = lang.value if lang else "ja"
    return None if value == "auto" else value


# Attachment types /summarize_audio accepts (Discord's content_type can be
# missing, so the extension is checked too).
_AUDIO_EXTENSIONS = {
    ".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".oga",
    ".webm", ".mp4", ".mov", ".mkv", ".wma", ".amr",
}


async def _reply_with_summary(
    interaction: discord.Interaction,
    key: str,
    run,
    link: str | None,
    transcript: bool,
) -> None:
    """Await ``run(progress)`` and edit the deferred reply with the summary.

    ``key`` names the cache entry (used for attachment filenames); ``link``
    becomes the embed URL when set. The interaction must be deferred.
    """

    async def progress(text: str) -> None:
        await interaction.edit_original_response(content=text)

    try:
        row = await run(progress)
    except SummarizeError as exc:
        await interaction.edit_original_response(content=f"❌ {exc}")
        return
    except Exception:
        logger.exception("Summarize failed for %s", key)
        await interaction.edit_original_response(content="❌ 摘要時發生未預期的錯誤，請稍後再試。")
        return

    safe_key = re.sub(r"[^A-Za-z0-9_-]+", "_", key)
    title = row.get("title") or key
    summary = row["summary"]

    files = []
    if len(summary) <= 4096:
        content = None
        embed = discord.Embed(
            title=title[:256], url=link, description=summary, color=0xFF0000
        )
    else:
        # Over the embed limit: send the summary as a Markdown attachment.
        content = f"📝 **{title[:200]}**" + (f"\n{link}" if link else "")
        embed = None
        header = f"# {title}\n\n" + (f"{link}\n\n" if link else "")
        files.append(
            discord.File(
                io.BytesIO(f"{header}{summary}\n".encode()),
                filename=f"{safe_key}-summary.md",
            )
        )
    if transcript:
        files.append(
            discord.File(
                io.BytesIO(row["transcript"].encode()),
                filename=f"{safe_key}-transcript.txt",
            )
        )

    try:
        await interaction.edit_original_response(
            content=content, embed=embed, attachments=files
        )
    except discord.HTTPException:
        # Past Discord's 15-minute interaction window the token is dead; post
        # to the channel instead so the (already cached) result isn't lost.
        logger.warning("Summarize reply for %s failed; posting to channel", key)
        if interaction.channel is not None:
            for f in files:
                f.reset()
            await interaction.channel.send(
                content=f"{interaction.user.mention} " + (content or ""),
                embed=embed,
                files=files,
            )
    logger.info(
        "User %s(%d) summarized %s (source=%s cached=%s)",
        interaction.user,
        interaction.user.id,
        key,
        row["source"],
        row.get("cached"),
    )


@bot.tree.command(name="summarize", description="摘要 YouTube 影片")
@app_commands.describe(
    url="YouTube 影片網址或影片 ID",
    lang="影片的語言（預設日文）",
    transcript="是否附上完整逐字稿（預設 False）",
)
@app_commands.choices(lang=_SUMMARY_LANG_CHOICES)
async def summarize(
    interaction: discord.Interaction,
    url: str,
    lang: app_commands.Choice[str] | None = None,
    transcript: bool = False,
):
    reason = bot.summarize_available()
    if reason:
        await interaction.response.send_message("❌ " + reason, ephemeral=True)
        return
    video_id = parse_video_id(url)
    if not video_id:
        await interaction.response.send_message(
            "❌ 無法辨識影片網址，請提供 YouTube 影片網址或 11 碼影片 ID。",
            ephemeral=True,
        )
        return

    await interaction.response.defer()
    await _reply_with_summary(
        interaction,
        video_id,
        lambda progress: bot.summarize_video(video_id, progress, _lang_value(lang)),
        f"https://youtu.be/{video_id}",
        transcript,
    )


@bot.tree.command(
    name="summarize_audio",
    description="摘要上傳的音檔，或 Google Drive／Dropbox 連結",
)
@app_commands.describe(
    file="音檔或影片檔（受 Discord 上傳大小限制）",
    url="Google Drive／Dropbox 分享連結（需設為「知道連結的任何人」可檢視）",
    lang="音檔的語言（預設日文）",
    transcript="是否附上完整逐字稿（預設 False）",
)
@app_commands.choices(lang=_SUMMARY_LANG_CHOICES)
async def summarize_audio(
    interaction: discord.Interaction,
    file: discord.Attachment | None = None,
    url: str | None = None,
    lang: app_commands.Choice[str] | None = None,
    transcript: bool = False,
):
    reason = bot.summarize_available()
    if reason:
        await interaction.response.send_message("❌ " + reason, ephemeral=True)
        return
    if (file is None) == (not url):
        await interaction.response.send_message(
            "❌ 請擇一提供：上傳檔案（file）或分享連結（url）。", ephemeral=True
        )
        return

    if file is not None:
        ext = os.path.splitext(file.filename)[1].lower()
        ctype = (file.content_type or "").split(";")[0]
        if not (ctype.startswith(("audio/", "video/")) or ext in _AUDIO_EXTENSIONS):
            await interaction.response.send_message(
                "❌ 只支援音檔或影片檔（mp3、m4a、wav、ogg、mp4…）。", ephemeral=True
            )
            return
        key = f"att:{file.id}"
        fetch_url = file.url
        title = file.filename
        link = None
    else:
        parsed = parse_media_url(url)
        if parsed is None:
            if parse_video_id(url):
                hint = "YouTube 影片請改用 `/summarize`。"
            else:
                hint = "目前只支援 Google Drive、Dropbox 與 Discord 附件連結。"
            await interaction.response.send_message(f"❌ {hint}", ephemeral=True)
            return
        key, fetch_url = parsed
        title = None
        link = url.strip()

    await interaction.response.defer()
    await _reply_with_summary(
        interaction,
        key,
        lambda progress: bot.summarize_media(
            key, fetch_url, title, progress, _lang_value(lang)
        ),
        link,
        transcript,
    )


@bot.tree.command(name="draw", description="抽籤：從候選項目中隨機抽出指定數量")
@app_commands.describe(
    options="候選項目，用 , 、 ; 或換行分隔（沒有分隔符號時以空白分隔）",
    count="要抽出幾個（預設 1，不重複抽取）",
)
async def draw(interaction: discord.Interaction, options: str, count: int = 1):
    try:
        pool = parse_draw_options(options)
        winners = draw_winners(pool, count)
    except DrawError as exc:
        await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
        return

    if len(winners) == 1:
        result = f"🎉 **{winners[0]}**"
    else:
        result = "\n".join(f"{i}. **{name}**" for i, name in enumerate(winners, 1))

    embed = discord.Embed(
        title=f"🎲 抽籤結果（{len(winners)} / {len(pool)}）",
        description=result,
        color=0x9B59B6,
        timestamp=interaction.created_at,
    )

    pool_text = "、".join(pool)
    if len(pool_text) > 1000:
        pool_text = pool_text[:1000] + "…"
    embed.add_field(name="候選項目", value=pool_text, inline=False)
    embed.set_footer(text=f"由 {interaction.user.name} 抽出")

    # Draws are public on purpose: a result only others can't see isn't a draw.
    await interaction.response.send_message(embed=embed)
    logger.info(
        "Draw by %s(%d): %d of %d -> %s",
        interaction.user,
        interaction.user.id,
        len(winners),
        len(pool),
        winners,
    )


def _role_reminder_error(
    interaction: discord.Interaction,
    role: discord.Role,
    delivery: app_commands.Choice[str] | None,
) -> str | None:
    """Why ``role`` can't be the target of a reminder set here, or ``None``."""
    if interaction.guild is None:
        return "身分組只能在伺服器裡提醒。"
    if delivery is not None and delivery.value == DELIVERY_DM:
        return "身分組沒辦法私訊，只能在這個頻道公開 tag。把 delivery 留空就好。"
    # A post in this channel is the only route a role reminder has, so a
    # channel the bot can't write in is refused now rather than failing later.
    bot_perms = interaction.app_permissions
    can_send = (
        bot_perms.send_messages_in_threads
        if isinstance(interaction.channel, discord.Thread)
        else bot_perms.send_messages
    )
    if not (bot_perms.view_channel and can_send and bot_perms.embed_links):
        return (
            "Bot 在這個頻道不能發訊息（或不能嵌入連結），到時候沒辦法在這裡 tag。"
            "請換個頻道，或請管理員調整 Bot 的權限。"
        )
    return role_target_error(
        role,
        author_can_mention_everyone=interaction.permissions.mention_everyone,
        bot_can_mention_everyone=bot_perms.mention_everyone,
    )


@bot.tree.command(name="remind", description="設定提醒：在指定時間提醒某個人或某個身分組")
@app_commands.describe(
    target="要提醒誰：某個人，或一個身分組（@everyone 只會通知看得到這個頻道的人）",
    time="時間，例如 30m、1h30m、明天 9:00、12/25 20:00、晚上9點半",
    message="提醒內容（可留空）",
    delivery="怎麼提醒（可留空，預設私訊；身分組一律在這個頻道公開 tag）",
)
@app_commands.choices(
    delivery=[
        app_commands.Choice(name="私訊（預設）", value=DELIVERY_DM),
        app_commands.Choice(name="在這個頻道公開 tag", value=DELIVERY_PUBLIC),
    ]
)
async def remind(
    interaction: discord.Interaction,
    target: discord.Member | discord.User | discord.Role,
    time: str,
    message: str = "",
    delivery: app_commands.Choice[str] | None = None,
):
    if isinstance(target, discord.Role):
        error = _role_reminder_error(interaction, target, delivery)
        if error:
            await interaction.response.send_message(f"❌ {error}", ephemeral=True)
            return
        # A role has no DMs: its reminder is always a post in this channel.
        target_type, mode, is_self = TARGET_ROLE, DELIVERY_PUBLIC, False
    else:
        if target.bot:
            await interaction.response.send_message(
                "❌ 不能提醒機器人。", ephemeral=True
            )
            return

        is_self = target.id == interaction.user.id

        # Keep the bot from being used to DM strangers: outside a shared server
        # you may only remind yourself, and inside one the target must be a
        # member.
        if interaction.guild is None:
            if not is_self:
                await interaction.response.send_message(
                    "❌ 在私訊只能提醒你自己。要提醒別人請到共同的伺服器中使用。",
                    ephemeral=True,
                )
                return
        elif not is_self and interaction.guild.get_member(target.id) is None:
            await interaction.response.send_message(
                "❌ 只能提醒這個伺服器裡的成員。", ephemeral=True
            )
            return
        target_type = TARGET_USER
        mode = delivery.value if delivery is not None else DELIVERY_DM

    message = message.strip()
    if len(message) > REMINDER_MAX_MESSAGE_LENGTH:
        await interaction.response.send_message(
            f"❌ 提醒內容太長了（{len(message)} 字），最多 "
            f"{REMINDER_MAX_MESSAGE_LENGTH} 字。",
            ephemeral=True,
        )
        return

    try:
        due = parse_reminder_time(time)
    except ReminderTimeError as exc:
        await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
        return

    pending = await asyncio.to_thread(
        bot.count_pending_reminders_sync, interaction.user.id
    )
    if pending >= REMINDER_MAX_PENDING_PER_USER:
        await interaction.response.send_message(
            f"❌ 你已經有 {pending} 則未送出的提醒，達到上限 "
            f"{REMINDER_MAX_PENDING_PER_USER} 則。",
            ephemeral=True,
        )
        return

    due_ts = int(due.timestamp())
    try:
        reminder_id = await asyncio.to_thread(
            bot.add_reminder_sync,
            creator_id=interaction.user.id,
            target_id=target.id,
            guild_id=interaction.guild.id if interaction.guild else 0,
            channel_id=interaction.channel_id or 0,
            message=message,
            due_ts=due_ts,
            delivery=mode,
            target_type=target_type,
        )
    except Exception:
        logger.exception(
            "Failed to store reminder for %s(%d)", interaction.user, interaction.user.id
        )
        await interaction.response.send_message(
            "❌ 儲存提醒失敗，請稍後再試。", ephemeral=True
        )
        return

    embed = discord.Embed(
        title="✅ 已設定提醒",
        description=message or "（沒有內容）",
        color=0x2ECC71,
        timestamp=interaction.created_at,
    )
    is_role = target_type == TARGET_ROLE
    # Mentions inside an embed never ping, so this confirmation is safe even
    # for @everyone.
    target_text = role_mention_text(target) if is_role else target.mention
    embed.add_field(name="對象", value=target_text, inline=True)
    embed.add_field(name="方式", value=_DELIVERY_LABELS[mode], inline=True)
    embed.add_field(name="時間", value=f"<t:{due_ts}:F>（<t:{due_ts}:R>）", inline=False)
    if is_role:
        # Discord only notifies people who can see the channel a mention is
        # posted in; say so, since "@everyone" reads like the whole server.
        channel = f"<#{interaction.channel_id}>"
        audience = (
            f"所有看得到 {channel} 的成員（不是整個伺服器）"
            if target.is_default()
            else f"{target_text} 裡看得到 {channel} 的成員"
        )
        embed.add_field(name="會通知", value=audience, inline=False)
    embed.set_footer(text=f"提醒編號 #{reminder_id}｜用 /remind_cancel 取消")

    # Reminders aimed at someone else are confirmed in public, so setting one
    # for another person -- or a whole role -- is never a silent action.
    await interaction.response.send_message(embed=embed, ephemeral=is_self)
    logger.info(
        "Reminder #%d set by %s(%d) for %s %s(%d) at %d via %s",
        reminder_id,
        interaction.user,
        interaction.user.id,
        target_type,
        target,
        target.id,
        due_ts,
        mode,
    )


def _reminder_choice_label(row: dict, viewer_id: int) -> str:
    """One-line label for a reminder, from ``viewer_id``'s point of view."""
    due = datetime.fromtimestamp(int(row["due_ts"]), tz=REMINDER_TZ)
    target_id = int(row["target_id"])
    if row.get("target_type") == TARGET_ROLE:
        who = f"→ {bot.reminder_role_label(row)}"
    elif target_id == viewer_id:
        who = "你" if int(row["creator_id"]) == viewer_id else "你（他人設定）"
    else:
        target = bot.get_user(target_id)
        who = f"→ {target.name if target else target_id}"
    body = (row["message"] or "（無內容）").replace("\n", " ")
    return f"#{row['id']} {due:%m/%d %H:%M} {who} {body}"


async def _pending_reminder_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[int]]:
    """Autocomplete over the caller's cancellable reminders (value = id)."""
    try:
        rows = await asyncio.to_thread(
            bot.list_reminders_sync, interaction.user.id
        )
    except Exception:
        logger.exception("Reminder autocomplete failed")
        return []
    current = (current or "").lower()
    choices: list[app_commands.Choice[int]] = []
    for row in rows:
        if row["status"] != "pending":
            continue
        label = _reminder_choice_label(row, interaction.user.id)
        if current and current not in label.lower():
            continue
        choices.append(app_commands.Choice(name=label[:100], value=int(row["id"])))
        if len(choices) >= 25:
            break
    return choices


@bot.tree.command(name="remind_list", description="查看你設定的、以及別人設給你的提醒")
async def remind_list(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    try:
        rows = await asyncio.to_thread(
            bot.list_reminders_sync, interaction.user.id
        )
    except Exception:
        logger.exception(
            "Failed to list reminders for %s(%d)",
            interaction.user,
            interaction.user.id,
        )
        await interaction.followup.send("❌ 讀取提醒失敗，請稍後再試。", ephemeral=True)
        return

    if not rows:
        await interaction.followup.send(
            "你目前沒有任何待送出的提醒。用 `/remind` 設定一個吧。", ephemeral=True
        )
        return

    uid = interaction.user.id
    mine = [row for row in rows if int(row["creator_id"]) == uid]
    for_me = [
        row
        for row in rows
        if int(row["target_id"]) == uid and int(row["creator_id"]) != uid
    ]

    lines: list[str] = []
    if mine:
        lines.append("**你設定的**")
        for row in mine:
            if row.get("target_type") == TARGET_ROLE:
                # Plain text, escaped: a literal "@everyone" here must not ping.
                target = discord.utils.escape_markdown(
                    discord.utils.escape_mentions(bot.reminder_role_label(row))
                )
            elif int(row["target_id"]) == uid:
                target = "你自己"
            else:
                target = f"<@{int(row['target_id'])}>"
            body = (row["message"] or "（無內容）").replace("\n", " ")
            mode = _DELIVERY_LABELS.get(row["delivery"], row["delivery"])
            lines.append(
                f"`#{row['id']}` <t:{int(row['due_ts'])}:f>（<t:{int(row['due_ts'])}:R>）"
                f" → {target}　{mode}\n　{body}"
            )
    if for_me:
        if lines:
            lines.append("")
        lines.append("**別人設給你的**")
        for row in for_me:
            body = (row["message"] or "（無內容）").replace("\n", " ")
            mode = _DELIVERY_LABELS.get(row["delivery"], row["delivery"])
            lines.append(
                f"`#{row['id']}` <t:{int(row['due_ts'])}:f>（<t:{int(row['due_ts'])}:R>）"
                f" ← <@{int(row['creator_id'])}>　{mode}\n　{body}"
            )

    await _send_paginated_lines(
        interaction,
        f"⏰ 待送出的提醒（{len(rows)} 則）",
        lines,
        footer="用 `/remind_cancel` 取消其中一則。",
    )


@bot.tree.command(name="remind_cancel", description="取消一則還沒送出的提醒")
@app_commands.describe(reminder_id="要取消的提醒編號（見 /remind_list，可直接選）")
@app_commands.autocomplete(reminder_id=_pending_reminder_autocomplete)
async def remind_cancel(interaction: discord.Interaction, reminder_id: int):
    try:
        outcome = await asyncio.to_thread(
            bot.cancel_reminder_sync, reminder_id, interaction.user.id
        )
    except Exception:
        logger.exception(
            "Failed to cancel reminder #%d for %s(%d)",
            reminder_id,
            interaction.user,
            interaction.user.id,
        )
        await interaction.response.send_message(
            "❌ 取消提醒失敗，請稍後再試。", ephemeral=True
        )
        return

    replies = {
        "cancelled": f"✅ 已取消提醒 `#{reminder_id}`。",
        "already_done": f"⚠️ 提醒 `#{reminder_id}` 已經送出或已取消了。",
        "not_found": f"❌ 找不到提醒 `#{reminder_id}`，或那不是你能取消的提醒。",
    }
    await interaction.response.send_message(
        replies.get(outcome, replies["not_found"]), ephemeral=True
    )
    logger.info(
        "Reminder #%d cancel by %s(%d) -> %s",
        reminder_id,
        interaction.user,
        interaction.user.id,
        outcome,
    )
