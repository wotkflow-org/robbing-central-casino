import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DATABASE_PATH", "casino.sqlite3")
TOKEN_EMOJI = "<:1543540233663021166:1587820328258904195>"

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN environment variable is missing.")

# Create the parent directory when using a Railway volume such as /data.
Path(DB_PATH).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def setup_database():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS balances (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                tokens INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS game_tables (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                game_name TEXT NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS table_players (
                table_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY (table_id, user_id),
                FOREIGN KEY (table_id) REFERENCES game_tables(id) ON DELETE CASCADE
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS staff_roles (
                guild_id INTEGER NOT NULL,
                role_id INTEGER NOT NULL,
                PRIMARY KEY (guild_id, role_id)
            )
        """)


def get_balance(guild_id: int, user_id: int) -> int:
    with db() as conn:
        row = conn.execute(
            "SELECT tokens FROM balances WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)
        ).fetchone()
        return int(row["tokens"]) if row else 0


def save_balance(guild_id: int, user: discord.User | discord.Member, tokens: int):
    with db() as conn:
        conn.execute("""
            INSERT INTO balances (guild_id, user_id, username, tokens)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id)
            DO UPDATE SET username=excluded.username, tokens=excluded.tokens
        """, (guild_id, user.id, user.display_name, tokens))


def get_active_tables_for_player(guild_id: int, user_id: int):
    with db() as conn:
        return conn.execute("""
            SELECT DISTINCT t.id, t.channel_id, t.message_id
            FROM game_tables t
            JOIN table_players p ON p.table_id=t.id
            WHERE t.guild_id=? AND t.status='active' AND p.user_id=?
        """, (guild_id, user_id)).fetchall()


def get_staff_role_ids(guild_id: int) -> set[int]:
    with db() as conn:
        rows = conn.execute(
            "SELECT role_id FROM staff_roles WHERE guild_id=?",
            (guild_id,)
        ).fetchall()
    return {int(row["role_id"]) for row in rows}


def is_server_manager(member: discord.Member) -> bool:
    permissions = member.guild_permissions
    return permissions.administrator or permissions.manage_guild


def has_staff_access(member: discord.Member) -> bool:
    if is_server_manager(member):
        return True
    allowed_role_ids = get_staff_role_ids(member.guild.id)
    return any(role.id in allowed_role_ids for role in member.roles)


def staff_only():
    async def predicate(interaction: discord.Interaction):
        return (
            interaction.guild is not None
            and isinstance(interaction.user, discord.Member)
            and has_staff_access(interaction.user)
        )
    return app_commands.check(predicate)


def server_manager_only():
    async def predicate(interaction: discord.Interaction):
        return (
            interaction.guild is not None
            and isinstance(interaction.user, discord.Member)
            and is_server_manager(interaction.user)
        )
    return app_commands.check(predicate)


async def require_guild(interaction: discord.Interaction) -> bool:
    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used inside a server.", ephemeral=True
        )
        return False
    return True


async def refresh_table_message(table_id: int, channel_id: int, message_id: int):
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return

    try:
        message = await channel.fetch_message(message_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException, AttributeError):
        return

    embed = build_table_embed(table_id)
    if embed:
        try:
            await message.edit(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass


async def refresh_player_tables(guild_id: int, user_id: int):
    for row in get_active_tables_for_player(guild_id, user_id):
        await refresh_table_message(row["id"], row["channel_id"], row["message_id"])


def build_table_embed(table_id: int):
    with db() as conn:
        table = conn.execute(
            "SELECT * FROM game_tables WHERE id=?", (table_id,)
        ).fetchone()
        if not table:
            return None

        players = conn.execute("""
            SELECT b.user_id, b.username, b.tokens
            FROM table_players p
            JOIN balances b
              ON b.user_id=p.user_id AND b.guild_id=?
            WHERE p.table_id=?
            ORDER BY b.tokens DESC, b.username COLLATE NOCASE ASC
        """, (table["guild_id"], table_id)).fetchall()

    active = table["status"] == "active"
    player_count = len(players)
    progress = "▰" * player_count + "▱" * (10 - player_count)

    embed = discord.Embed(
        title=f"🎰  {table['game_name']}",
        description=(
            f"**TABLE #{table_id}**  ·  "
            f"{'🟢 OPEN' if active else '🔴 CLOSED'}\n"
            f"**{player_count}/10 players**  `{progress}`"
        ),
        color=discord.Color.gold() if active else discord.Color.dark_grey(),
        timestamp=datetime.now(timezone.utc)
    )

    if players:
        left_players = players[:5]
        right_players = players[5:10]

        def format_players(player_rows, start_rank):
            if not player_rows:
                return "—"
            return "\n\n".join(
                f"**{start_rank + index:02d}.** <@{player['user_id']}>\n"
                f"`{player['tokens']:,}` {TOKEN_EMOJI}"
                for index, player in enumerate(player_rows)
            )

        embed.add_field(
            name="PLAYERS 01–05",
            value=format_players(left_players, 1),
            inline=True
        )
        embed.add_field(
            name="PLAYERS 06–10",
            value=format_players(right_players, 6),
            inline=True
        )
        total = sum(int(player["tokens"]) for player in players)
    else:
        embed.add_field(
            name="WAITING FOR PLAYERS",
            value="No players have joined this table yet.",
            inline=False
        )
        total = 0

    embed.add_field(
        name="TOTAL TABLE BALANCE",
        value=f"**{total:,} {TOKEN_EMOJI}**",
        inline=False
    )
    embed.set_footer(text="Balances update automatically when staff adjusts tokens.")
    return embed


@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"Logged in as {bot.user}. Synced {len(synced)} slash commands.")
    except Exception as exc:
        print(f"Command sync failed: {exc}")


# -------------------- STAFF ROLE MANAGEMENT --------------------

staffrole_group = app_commands.Group(
    name="staffrole",
    description="Choose which server roles can use casino staff commands."
)


@staffrole_group.command(name="add", description="Allow a role to use casino staff commands.")
@app_commands.describe(role="Role that should be allowed to manage casino tokens and tables")
@server_manager_only()
async def staffrole_add(interaction: discord.Interaction, role: discord.Role):
    if not await require_guild(interaction):
        return

    with db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO staff_roles (guild_id, role_id) VALUES (?, ?)",
            (interaction.guild_id, role.id)
        )

    await interaction.response.send_message(
        f"✅ {role.mention} can now use the casino staff commands.",
        ephemeral=True
    )


@staffrole_group.command(name="remove", description="Remove a role's casino staff access.")
@app_commands.describe(role="Role to remove from the casino staff list")
@server_manager_only()
async def staffrole_remove(interaction: discord.Interaction, role: discord.Role):
    if not await require_guild(interaction):
        return

    with db() as conn:
        cursor = conn.execute(
            "DELETE FROM staff_roles WHERE guild_id=? AND role_id=?",
            (interaction.guild_id, role.id)
        )

    if cursor.rowcount:
        message = f"Removed {role.mention} from the casino staff roles."
    else:
        message = f"{role.mention} wasn't in the casino staff role list."

    await interaction.response.send_message(message, ephemeral=True)


@staffrole_group.command(name="list", description="Show roles allowed to use casino staff commands.")
@server_manager_only()
async def staffrole_list(interaction: discord.Interaction):
    if not await require_guild(interaction):
        return

    role_ids = get_staff_role_ids(interaction.guild_id)
    roles = [
        interaction.guild.get_role(role_id)
        for role_id in role_ids
    ]
    roles = [role for role in roles if role is not None]

    embed = discord.Embed(
        title="🛡️ Casino Staff Roles",
        description=(
            "\n".join(role.mention for role in roles)
            if roles else "No staff roles have been configured."
        ),
        color=discord.Color.gold()
    )
    embed.set_footer(text="Server administrators and members with Manage Server always have access.")
    await interaction.response.send_message(embed=embed, ephemeral=True)


bot.tree.add_command(staffrole_group)


# -------------------- TOKEN COMMANDS --------------------

@bot.tree.command(name="add", description="Add tokens to a participant.")
@app_commands.describe(user="Participant", amount="Number of tokens to add")
@staff_only()
async def add_tokens(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: app_commands.Range[int, 1, 1_000_000_000]
):
    if not await require_guild(interaction):
        return

    current = get_balance(interaction.guild_id, user.id)
    new_balance = current + amount
    save_balance(interaction.guild_id, user, new_balance)
    await refresh_player_tables(interaction.guild_id, user.id)

    await interaction.response.send_message(
        f"Added **{amount:,} {TOKEN_EMOJI}** to {user.mention}. "
        f"New balance: **{new_balance:,} {TOKEN_EMOJI}**.",
        ephemeral=True
    )


@bot.tree.command(name="deduct", description="Deduct tokens from a participant.")
@app_commands.describe(user="Participant", amount="Number of tokens to deduct")
@staff_only()
async def deduct_tokens(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: app_commands.Range[int, 1, 1_000_000_000]
):
    if not await require_guild(interaction):
        return

    current = get_balance(interaction.guild_id, user.id)
    new_balance = max(0, current - amount)
    save_balance(interaction.guild_id, user, new_balance)
    await refresh_player_tables(interaction.guild_id, user.id)

    await interaction.response.send_message(
        f"Deducted **{current - new_balance:,} {TOKEN_EMOJI}** from {user.mention}. "
        f"New balance: **{new_balance:,} {TOKEN_EMOJI}**.",
        ephemeral=True
    )


@bot.tree.command(name="set", description="Set a participant's exact token balance.")
@app_commands.describe(user="Participant", amount="New token balance")
@staff_only()
async def set_tokens(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: app_commands.Range[int, 0, 1_000_000_000]
):
    if not await require_guild(interaction):
        return

    save_balance(interaction.guild_id, user, amount)
    await refresh_player_tables(interaction.guild_id, user.id)

    await interaction.response.send_message(
        f"Set {user.mention}'s balance to **{amount:,} {TOKEN_EMOJI}**.",
        ephemeral=True
    )


@bot.tree.command(name="balance", description="Check your token balance.")
async def balance(interaction: discord.Interaction):
    if not await require_guild(interaction):
        return

    amount = get_balance(interaction.guild_id, interaction.user.id)
    await interaction.response.send_message(
        f"Your balance: **{amount:,} {TOKEN_EMOJI}**.",
        ephemeral=True
    )


def build_leaderboard_embed(rows, page):
    per_page = 10
    total_pages = max(1, (len(rows) + per_page - 1) // per_page)
    start = page * per_page
    page_rows = rows[start:start + per_page]

    embed = discord.Embed(
        title="🏆 Robbing Central Casino Leaderboard",
        description=f"All participants ranked by token balance. Page **{page + 1}/{total_pages}**",
        color=discord.Color.gold()
    )

    if not rows:
        embed.description = "No participants have been added yet."
        return embed

    lines = []
    for offset, row in enumerate(page_rows):
        rank = start + offset + 1
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank, f"`#{rank}`")
        lines.append(f"{medal} <@{row['user_id']}> — **{row['tokens']:,} {TOKEN_EMOJI}**")

    embed.add_field(name="Rankings", value="\n\n".join(lines), inline=False)
    embed.set_footer(text=f"Showing {start + 1}–{start + len(page_rows)} of {len(rows)} participants")
    return embed


class LeaderboardView(discord.ui.View):
    def __init__(self, rows, owner_id):
        super().__init__(timeout=180)
        self.rows = rows
        self.owner_id = owner_id
        self.page = 0
        self.total_pages = max(1, (len(rows) + 9) // 10)
        self.update_buttons()

    def update_buttons(self):
        self.previous_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the person who opened this leaderboard can change its page.",
                ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Previous", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def previous_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        self.update_buttons()
        await interaction.response.edit_message(
            embed=build_leaderboard_embed(self.rows, self.page),
            view=self
        )

    @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = min(self.total_pages - 1, self.page + 1)
        self.update_buttons()
        await interaction.response.edit_message(
            embed=build_leaderboard_embed(self.rows, self.page),
            view=self
        )


@bot.tree.command(name="leaderboard", description="Show all event participants ranked by token balance.")
async def leaderboard(interaction: discord.Interaction):
    if not await require_guild(interaction):
        return

    with db() as conn:
        rows = conn.execute("""
            SELECT user_id, username, tokens
            FROM balances
            WHERE guild_id=?
            ORDER BY tokens DESC, username COLLATE NOCASE ASC
        """, (interaction.guild_id,)).fetchall()

    rows = [dict(row) for row in rows]
    view = LeaderboardView(rows, interaction.user.id)
    await interaction.response.send_message(
        embed=build_leaderboard_embed(rows, 0),
        view=view
    )


# -------------------- GAME TABLE COMMANDS --------------------

table_group = app_commands.Group(
    name="table",
    description="Manage active casino game tables."
)


@table_group.command(name="create", description="Create a game table in this channel.")
@app_commands.describe(game="Name of the game, e.g. Poker or UNO")
@staff_only()
async def table_create(interaction: discord.Interaction, game: str):
    if not await require_guild(interaction):
        return

    game = game.strip()
    if not game or len(game) > 60:
        await interaction.response.send_message(
            "Game name must be between 1 and 60 characters.",
            ephemeral=True
        )
        return

    with db() as conn:
        cursor = conn.execute("""
            INSERT INTO game_tables
                (guild_id, game_name, channel_id, message_id, status, created_at)
            VALUES (?, ?, ?, 0, 'active', ?)
        """, (
            interaction.guild_id,
            game,
            interaction.channel_id,
            datetime.now(timezone.utc).isoformat()
        ))
        table_id = cursor.lastrowid

    embed = build_table_embed(table_id)
    await interaction.response.send_message(embed=embed)
    message = await interaction.original_response()

    with db() as conn:
        conn.execute(
            "UPDATE game_tables SET message_id=? WHERE id=?",
            (message.id, table_id)
        )

    await interaction.followup.send(
        f"Created **{game}** table `#{table_id}`.",
        ephemeral=True
    )


@table_group.command(name="add", description="Add one or multiple players to an active table.")
@app_commands.describe(
    user="Add one player",
    users="Or add multiple players, separated by commas (mentions, IDs, or exact usernames)"
)
@staff_only()
async def table_add(
    interaction: discord.Interaction,
    table_id: app_commands.Range[int, 1, 2_147_483_647],
    user: discord.Member | None = None,
    users: str | None = None
):
    if not await require_guild(interaction):
        return

    if user is None and not users:
        await interaction.response.send_message(
            "Provide a player in **user** or a comma-separated list in **users**.",
            ephemeral=True
        )
        return

    if user is not None and users:
        await interaction.response.send_message(
            "Use either **user** or **users**, not both.",
            ephemeral=True
        )
        return

    with db() as conn:
        table = conn.execute(
            "SELECT * FROM game_tables WHERE id=? AND guild_id=? AND status='active'",
            (table_id, interaction.guild_id)
        ).fetchone()

        if not table:
            await interaction.response.send_message(
                "That active table was not found.",
                ephemeral=True
            )
            return

        current_ids = {
            int(row["user_id"])
            for row in conn.execute(
                "SELECT user_id FROM table_players WHERE table_id=?",
                (table_id,)
            ).fetchall()
        }

        requested_members = []
        unresolved = []

        if user is not None:
            requested_members = [user]
        else:
            parts = [part.strip() for part in users.split(",") if part.strip()]
            if not parts:
                await interaction.response.send_message(
                    "Enter at least one player.",
                    ephemeral=True
                )
                return

            for part in parts:
                mention_match = re.fullmatch(r"<@!?(\d+)>", part)
                id_match = re.fullmatch(r"\d+", part)
                member = None

                if mention_match or id_match:
                    member_id = int(
                        mention_match.group(1) if mention_match else part
                    )
                    member = interaction.guild.get_member(member_id)
                    if member is None:
                        try:
                            member = await interaction.guild.fetch_member(member_id)
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                            member = None
                else:
                    matches = [
                        candidate for candidate in interaction.guild.members
                        if candidate.name.casefold() == part.casefold()
                        or candidate.display_name.casefold() == part.casefold()
                    ]
                    if len(matches) == 1:
                        member = matches[0]
                    elif len(matches) > 1:
                        unresolved.append(f"{part} (name is ambiguous; use a mention or ID)")
                        continue

                if member is None:
                    unresolved.append(part)
                else:
                    requested_members.append(member)

        if unresolved:
            await interaction.response.send_message(
                "I couldn't identify these players: " + ", ".join(unresolved) +
                ". Use @mentions or user IDs in the comma-separated list.",
                ephemeral=True
            )
            return

        unique_members = []
        seen_ids = set(current_ids)
        for member in requested_members:
            if member.id not in seen_ids:
                unique_members.append(member)
                seen_ids.add(member.id)

        if not unique_members:
            await interaction.response.send_message(
                "Those players are already on this table.",
                ephemeral=True
            )
            return

        remaining_slots = 10 - len(current_ids)
        if len(unique_members) > remaining_slots:
            await interaction.response.send_message(
                f"This table has **{len(current_ids)}/10** players and only "
                f"**{remaining_slots}** slot(s) left. Remove players or choose a smaller list.",
                ephemeral=True
            )
            return

        for member in unique_members:
            conn.execute(
                "INSERT OR IGNORE INTO table_players (table_id, user_id) VALUES (?, ?)",
                (table_id, member.id)
            )
            conn.execute("""
                INSERT INTO balances (guild_id, user_id, username, tokens)
                VALUES (?, ?, ?, 0)
                ON CONFLICT(guild_id, user_id)
                DO UPDATE SET username=excluded.username
            """, (interaction.guild_id, member.id, member.display_name))

    await refresh_table_message(table_id, table["channel_id"], table["message_id"])

    mentions = ", ".join(member.mention for member in unique_members)
    await interaction.response.send_message(
        f"Added **{len(unique_members)}** player(s) to table `#{table_id}`: {mentions}\n"
        f"Table capacity: **{len(current_ids) + len(unique_members)}/10**.",
        ephemeral=True
    )


@table_group.command(name="remove", description="Remove a player from an active table.")
@app_commands.describe(table_id="Table number", user="Player to remove")
@staff_only()
async def table_remove(
    interaction: discord.Interaction,
    table_id: app_commands.Range[int, 1, 2_147_483_647],
    user: discord.Member
):
    if not await require_guild(interaction):
        return

    with db() as conn:
        table = conn.execute(
            "SELECT * FROM game_tables WHERE id=? AND guild_id=? AND status='active'",
            (table_id, interaction.guild_id)
        ).fetchone()

        if not table:
            await interaction.response.send_message(
                "That active table was not found.",
                ephemeral=True
            )
            return

        conn.execute(
            "DELETE FROM table_players WHERE table_id=? AND user_id=?",
            (table_id, user.id)
        )

    await refresh_table_message(table_id, table["channel_id"], table["message_id"])
    await interaction.response.send_message(
        f"Removed {user.mention} from table `#{table_id}`.",
        ephemeral=True
    )


@table_group.command(name="view", description="Post a public view of a table.")
@app_commands.describe(table_id="Table number")
@staff_only()
async def table_view(
    interaction: discord.Interaction,
    table_id: app_commands.Range[int, 1, 2_147_483_647]
):
    if not await require_guild(interaction):
        return

    with db() as conn:
        table = conn.execute(
            "SELECT guild_id FROM game_tables WHERE id=?",
            (table_id,)
        ).fetchone()

    if not table or table["guild_id"] != interaction.guild_id:
        await interaction.response.send_message(
            "That table was not found in this server.",
            ephemeral=True
        )
        return

    embed = build_table_embed(table_id)
    await interaction.response.send_message(embed=embed, ephemeral=False)


@table_group.command(name="close", description="Close a game table.")
@app_commands.describe(table_id="Table number")
@staff_only()
async def table_close(
    interaction: discord.Interaction,
    table_id: app_commands.Range[int, 1, 2_147_483_647]
):
    if not await require_guild(interaction):
        return

    with db() as conn:
        table = conn.execute(
            "SELECT * FROM game_tables WHERE id=? AND guild_id=? AND status='active'",
            (table_id, interaction.guild_id)
        ).fetchone()

        if not table:
            await interaction.response.send_message(
                "That active table was not found.",
                ephemeral=True
            )
            return

        conn.execute(
            "UPDATE game_tables SET status='closed' WHERE id=?",
            (table_id,)
        )

    # Update the original table embed so it visibly shows CLOSED.
    await refresh_table_message(
        table_id,
        table["channel_id"],
        table["message_id"]
    )

    # Announce the closure publicly in the channel where the table was created.
    channel = bot.get_channel(table["channel_id"])
    if channel is None:
        try:
            channel = await bot.fetch_channel(table["channel_id"])
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            channel = None

    if channel is not None:
        try:
            await channel.send(
                f"🔴 **{table['game_name']} — Table #{table_id} is now CLOSED.**\n"
                "This game table is no longer active."
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

    await interaction.response.send_message(
        f"Closed table `#{table_id}`.",
        ephemeral=True
    )


bot.tree.add_command(table_group)


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):
    if isinstance(error, app_commands.CheckFailure):
        message = (
            "You need Administrator, Manage Server, or a configured casino staff role "
            "to use that command."
        )
    else:
        print(f"Slash command error: {error!r}")
        message = "Something went wrong. Please try again or check the bot logs."

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


setup_database()
bot.run(TOKEN)
