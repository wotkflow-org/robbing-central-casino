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
        conn.execute("""
            CREATE TABLE IF NOT EXISTS poker_tables (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL DEFAULT 0,
                big_blind INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'waiting',
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS poker_players (
                table_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                joined_at TEXT NOT NULL,
                PRIMARY KEY (table_id, user_id),
                FOREIGN KEY (table_id) REFERENCES poker_tables(id) ON DELETE CASCADE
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
        """, (guild_id, user.id, getattr(user, "display_name", getattr(user, "name", str(user.id))), tokens))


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
    print("\\n" + "=" * 60)
    print("ROBBING CENTRAL CASINO BOT")
    print("=" * 60)
    print(f"Logged in as: {bot.user} (ID: {bot.user.id})")
    print(f"Connected servers: {len(bot.guilds)}")

    try:
        local_commands = bot.tree.get_commands()
        print(f"Commands registered locally: {len(local_commands)}")
        for command in local_commands:
            print(f"  /{command.name}")

        synced = await bot.tree.sync()
        print(f"Global slash commands synced successfully: {len(synced)}")
        for command in synced:
            print(f"  /{command.name}")

        print("Command sync finished. Commands are registered globally.")
    except Exception as exc:
        print(f"GLOBAL SLASH COMMAND SYNC FAILED: {type(exc).__name__}: {exc}")

    print("=" * 60 + "\\n")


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




# -------------------- TEXAS HOLD'EM POKER --------------------

POKER_MAX_PLAYERS = 5
POKER_GAMES = {}


def poker_card_text(card):
    rank, suit = card
    symbols = {"S": "♠️", "H": "♥️", "D": "♦️", "C": "♣️"}
    names = {11: "J", 12: "Q", 13: "K", 14: "A"}
    return f"{names.get(rank, str(rank))}{symbols[suit]}"


def poker_cards_text(cards):
    return "  ".join(f"`{poker_card_text(card)}`" for card in cards) if cards else "—"


def poker_deck():
    import random
    deck = [(rank, suit) for suit in "SHDC" for rank in range(2, 15)]
    random.shuffle(deck)
    return deck


def poker_five_card_rank(cards):
    values = sorted((card[0] for card in cards), reverse=True)
    counts = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1

    groups = sorted(((count, value) for value, count in counts.items()), reverse=True)
    unique = sorted(set(values), reverse=True)
    flush = len({card[1] for card in cards}) == 1

    straight_high = 0
    if len(unique) == 5:
        if unique[0] - unique[-1] == 4:
            straight_high = unique[0]
        elif unique == [14, 5, 4, 3, 2]:
            straight_high = 5

    if flush and straight_high:
        return (8, straight_high)
    if groups[0][0] == 4:
        quad = groups[0][1]
        kicker = max(value for value in values if value != quad)
        return (7, quad, kicker)
    if groups[0][0] == 3 and groups[1][0] == 2:
        return (6, groups[0][1], groups[1][1])
    if flush:
        return (5, *values)
    if straight_high:
        return (4, straight_high)
    if groups[0][0] == 3:
        trip = groups[0][1]
        kickers = sorted((value for value in values if value != trip), reverse=True)
        return (3, trip, *kickers)
    pairs = sorted((value for count, value in groups if count == 2), reverse=True)
    if len(pairs) == 2:
        kicker = max(value for value in values if value not in pairs)
        return (2, pairs[0], pairs[1], kicker)
    if len(pairs) == 1:
        pair = pairs[0]
        kickers = sorted((value for value in values if value != pair), reverse=True)
        return (1, pair, *kickers)
    return (0, *values)


def poker_best_hand(cards):
    from itertools import combinations
    return max(poker_five_card_rank(list(combo)) for combo in combinations(cards, 5))


def poker_hand_name(rank):
    names = {
        8: "Straight flush", 7: "Four of a kind", 6: "Full house",
        5: "Flush", 4: "Straight", 3: "Three of a kind",
        2: "Two pair", 1: "One pair", 0: "High card"
    }
    return names[rank[0]]


def poker_get_table(table_id, guild_id):
    with db() as conn:
        table = conn.execute(
            "SELECT * FROM poker_tables WHERE id=? AND guild_id=?",
            (table_id, guild_id)
        ).fetchone()
        if not table:
            return None, []
        players = conn.execute(
            "SELECT user_id FROM poker_players WHERE table_id=? ORDER BY joined_at, user_id",
            (table_id,)
        ).fetchall()
    return table, [int(row["user_id"]) for row in players]


def poker_table_embed(table_id):
    with db() as conn:
        table = conn.execute(
            "SELECT * FROM poker_tables WHERE id=?", (table_id,)
        ).fetchone()
        if not table:
            return None
        players = conn.execute("""
            SELECT p.user_id, COALESCE(b.tokens, 0) AS tokens
            FROM poker_players p
            LEFT JOIN balances b ON b.user_id=p.user_id AND b.guild_id=?
            WHERE p.table_id=?
            ORDER BY p.joined_at, p.user_id
        """, (table["guild_id"], table_id)).fetchall()

    status = table["status"]
    status_text = {
        "waiting": "🟢 WAITING FOR PLAYERS",
        "playing": "🟡 GAME IN PROGRESS",
        "finished": "🏁 HAND FINISHED",
        "closed": "🔴 CLOSED"
    }.get(status, status.upper())
    lines = [
        f"**Seat {i + 1}:** <@{row['user_id']}> · **{int(row['tokens']):,}** {TOKEN_EMOJI}"
        for i, row in enumerate(players)
    ]
    while len(lines) < POKER_MAX_PLAYERS:
        lines.append(f"**Seat {len(lines) + 1}:** *Available*")

    embed = discord.Embed(
        title=f"♠️ Texas Hold'em — Table #{table_id}",
        description=(
            f"{status_text}\n\n"
            f"**Small blind:** {int(table['big_blind']) // 2:,} {TOKEN_EMOJI}\n"
            f"**Big blind:** {int(table['big_blind']):,} {TOKEN_EMOJI}\n"
            f"**Players:** {len(players)}/{POKER_MAX_PLAYERS}\n\n"
            + "\n".join(lines)
        ),
        color=discord.Color.gold() if status == "waiting" else discord.Color.dark_grey()
    )
    embed.set_footer(text="Join using the button below. Your cards are sent privately by DM.")
    return embed


async def poker_refresh_table(table_id):
    with db() as conn:
        row = conn.execute(
            "SELECT channel_id, message_id FROM poker_tables WHERE id=?",
            (table_id,)
        ).fetchone()
    if not row or not row["message_id"]:
        return
    channel = bot.get_channel(row["channel_id"])
    if channel is None:
        try:
            channel = await bot.fetch_channel(row["channel_id"])
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return
    try:
        message = await channel.fetch_message(row["message_id"])
        table, _ = poker_get_table(table_id, message.guild.id)
        view = PokerLobbyView(table_id) if table and table["status"] == "waiting" else None
        await message.edit(embed=poker_table_embed(table_id), view=view)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException, AttributeError):
        pass


class PokerLobbyView(discord.ui.View):
    def __init__(self, table_id):
        super().__init__(timeout=None)
        self.table_id = table_id

    @discord.ui.button(label="Join Table", emoji="🪑", style=discord.ButtonStyle.success, custom_id="poker:join")
    async def join_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None:
            await interaction.response.send_message("Join from the server table message.", ephemeral=True)
            return

        table, players = poker_get_table(self.table_id, interaction.guild.id)
        if not table or table["status"] != "waiting":
            await interaction.response.send_message("This poker table is no longer accepting players.", ephemeral=True)
            return
        if interaction.user.id in players:
            await interaction.response.send_message("You're already seated at this table.", ephemeral=True)
            return
        if len(players) >= POKER_MAX_PLAYERS:
            await interaction.response.send_message("This table is full (5/5).", ephemeral=True)
            return

        balance_now = get_balance(interaction.guild.id, interaction.user.id)
        minimum = int(table["big_blind"])
        if balance_now < minimum:
            await interaction.response.send_message(
                f"You need at least **{minimum:,} {TOKEN_EMOJI}** to join this table.",
                ephemeral=True
            )
            return

        with db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO poker_players (table_id, user_id, joined_at) VALUES (?, ?, ?)",
                (self.table_id, interaction.user.id, datetime.now(timezone.utc).isoformat())
            )
        await interaction.response.send_message("🪑 You're seated at the poker table!", ephemeral=True)
        await poker_refresh_table(self.table_id)


class PokerRaiseModal(discord.ui.Modal):
    def __init__(self, game, user_id):
        super().__init__(title="Bet / Raise")
        self.game = game
        self.user_id = user_id
        self.amount = discord.ui.TextInput(
            label="Total amount to put in this round",
            placeholder="Example: 200",
            required=True,
            max_length=12
        )
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your turn.", ephemeral=True)
            return
        try:
            amount = int(str(self.amount.value).replace(",", "").strip())
        except ValueError:
            await interaction.response.send_message("Enter a whole-number token amount.", ephemeral=True)
            return
        await self.game.player_action(interaction, "raise", amount)


class PokerActionView(discord.ui.View):
    def __init__(self, game, user_id):
        super().__init__(timeout=900)
        self.game = game
        self.user_id = user_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("These buttons aren't for you.", ephemeral=True)
            return False
        if self.game.finished or self.game.current_player() != self.user_id:
            await interaction.response.send_message("It isn't your turn anymore.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Check / Call", emoji="🤝", style=discord.ButtonStyle.primary)
    async def call_button(self, interaction, button):
        await self.game.player_action(interaction, "call")

    @discord.ui.button(label="Bet / Raise", emoji="⬆️", style=discord.ButtonStyle.success)
    async def raise_button(self, interaction, button):
        await interaction.response.send_modal(PokerRaiseModal(self.game, self.user_id))

    @discord.ui.button(label="Fold", emoji="🏳️", style=discord.ButtonStyle.danger)
    async def fold_button(self, interaction, button):
        await self.game.player_action(interaction, "fold")


class PokerGame:
    def __init__(self, table_id, guild_id, channel_id, players, big_blind):
        self.table_id = table_id
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.players = list(players)
        self.big_blind = int(big_blind)
        self.small_blind = self.big_blind // 2
        self.deck = poker_deck()
        self.hands = {user_id: [self.deck.pop(), self.deck.pop()] for user_id in self.players}
        self.community = []
        self.contributions = {user_id: 0 for user_id in self.players}
        self.total_contributions = {user_id: 0 for user_id in self.players}
        self.folded = set()
        self.current_bets = {user_id: 0 for user_id in self.players}
        self.current_bet = 0
        self.pot = 0
        self.round_name = "Pre-flop"
        self.finished = False
        self.turn_index = 0
        self.last_raiser = None
        self.acted = set()
        self.lock = __import__("asyncio").Lock()

    def current_player(self):
        if self.finished:
            return None
        for offset in range(len(self.players)):
            user_id = self.players[(self.turn_index + offset) % len(self.players)]
            if user_id not in self.folded and self.current_bets[user_id] < 10**30:
                return user_id
        return None

    def next_player(self):
        for _ in range(len(self.players)):
            self.turn_index = (self.turn_index + 1) % len(self.players)
            user_id = self.players[self.turn_index]
            if user_id not in self.folded:
                return user_id
        return None

    async def send_private_hands(self):
        for user_id in self.players:
            user = bot.get_user(user_id)
            if user is None:
                try:
                    user = await bot.fetch_user(user_id)
                except discord.HTTPException:
                    return False
            embed = discord.Embed(
                title=f"♠️ Your private hand — Table #{self.table_id}",
                description=(
                    f"**Your cards:** {poker_cards_text(self.hands[user_id])}\\n"
                    "Keep these cards private. Your turn actions will arrive in a separate DM."
                ),
                color=discord.Color.dark_purple()
            )
            try:
                await user.send(embed=embed)
            except discord.Forbidden:
                return False
        return True

    async def send_turn(self):
        if self.finished:
            return
        user_id = self.current_player()
        if user_id is None:
            await self.finish_hand()
            return
        user = bot.get_user(user_id)
        if user is None:
            try:
                user = await bot.fetch_user(user_id)
            except discord.HTTPException:
                await self.player_action(None, "fold", actor_id=user_id)
                return
        owed = max(0, self.current_bet - self.current_bets[user_id])
        embed = discord.Embed(
            title=f"♠️ Your turn — Table #{self.table_id}",
            description=(
                f"**Round:** {self.round_name}\n"
                f"**Your cards:** {poker_cards_text(self.hands[user_id])}\n"
                f"**Community:** {poker_cards_text(self.community)}\n\n"
                f"**Pot:** {self.pot:,} {TOKEN_EMOJI}\n"
                f"**To call:** {owed:,} {TOKEN_EMOJI}\n"
                f"**Your balance:** {get_balance(self.guild_id, user_id):,} {TOKEN_EMOJI}\n\n"
                "Use the buttons below. Your cards are private."
            ),
            color=discord.Color.dark_purple()
        )
        try:
            await user.send(embed=embed, view=PokerActionView(self, user_id))
        except discord.Forbidden:
            await self.finish_hand(forced_winner=None, reason=f"<@{user_id}> has DMs disabled; hand cancelled.")
            return

        channel = bot.get_channel(self.channel_id)
        if channel:
            try:
                await channel.send(f"🎯 It's <@{user_id}>'s turn. Check your DMs.")
            except discord.HTTPException:
                pass

    async def player_action(self, interaction, action, amount=0, actor_id=None):
        async with self.lock:
            user_id = actor_id if actor_id is not None else interaction.user.id
            if self.finished or self.current_player() != user_id:
                if interaction is not None:
                    await interaction.response.send_message("It isn't your turn anymore.", ephemeral=True)
                return

            owed = max(0, self.current_bet - self.current_bets[user_id])
            if action == "fold":
                self.folded.add(user_id)
            elif action == "call":
                if owed > 0:
                    available = get_balance(self.guild_id, user_id)
                    if owed >= available:
                        if interaction is not None:
                            await interaction.response.send_message(
                                "You don't have enough tokens to call. Use Bet / Raise for a smaller legal raise, or fold.",
                                ephemeral=True
                            )
                        return
                    save_balance(self.guild_id, bot.get_user(user_id) or discord.Object(id=user_id),
                                 available - owed)
                    self.current_bets[user_id] += owed
                    self.total_contributions[user_id] += owed
                    self.pot += owed
                self.acted.add(user_id)
            elif action == "raise":
                available = get_balance(self.guild_id, user_id)
                min_total = self.current_bet + self.big_blind
                if amount < min_total or amount > available:
                    if interaction is not None:
                        await interaction.response.send_message(
                            f"Enter a total round contribution between **{min_total:,}** and **{available:,}** tokens.",
                            ephemeral=True
                        )
                    return
                additional = amount - self.current_bets[user_id]
                if additional <= 0 or additional >= available:
                    if interaction is not None:
                        await interaction.response.send_message(
                            "Your raise must be higher than the current bet and cannot use your entire remaining balance.",
                            ephemeral=True
                        )
                    return
                save_balance(self.guild_id, bot.get_user(user_id) or discord.Object(id=user_id),
                             available - additional)
                self.current_bets[user_id] = amount
                self.total_contributions[user_id] += additional
                self.pot += additional
                self.current_bet = amount
                self.last_raiser = user_id
                self.acted = {user_id}

            if interaction is not None:
                await interaction.response.send_message("Action accepted.", ephemeral=True)

            alive = [pid for pid in self.players if pid not in self.folded]
            if len(alive) == 1:
                await self.finish_hand(forced_winner=alive[0])
                return

            # Advance if every remaining player has matched the current bet and acted.
            if all(pid in self.acted and self.current_bets[pid] == self.current_bet for pid in alive):
                await self.advance_round()
                return

            self.next_player()
            await self.send_turn()

    async def advance_round(self):
        if self.finished:
            return
        self.current_bets = {user_id: 0 for user_id in self.players}
        self.current_bet = 0
        self.acted.clear()
        self.last_raiser = None
        if self.round_name == "Pre-flop":
            self.community.extend([self.deck.pop(), self.deck.pop(), self.deck.pop()])
            self.round_name = "Flop"
        elif self.round_name == "Flop":
            self.community.append(self.deck.pop())
            self.round_name = "Turn"
        elif self.round_name == "Turn":
            self.community.append(self.deck.pop())
            self.round_name = "River"
        else:
            await self.finish_hand()
            return
        self.turn_index = 0
        channel = bot.get_channel(self.channel_id)
        if channel:
            await channel.send(
                f"🃏 **{self.round_name}** — Community cards: {poker_cards_text(self.community)}\n"
                f"Pot: **{self.pot:,} {TOKEN_EMOJI}**"
            )
        await self.send_turn()

    async def finish_hand(self, forced_winner=None, reason=None):
        if self.finished:
            return
        self.finished = True
        if reason:
            winners = []
            hand_label = "Cancelled"
        elif forced_winner is None and len([pid for pid in self.players if pid not in self.folded]) > 1:
            # Complete the board if the betting ends early, then compare hands.
            while len(self.community) < 5:
                if len(self.community) == 0:
                    self.community.extend([self.deck.pop(), self.deck.pop(), self.deck.pop()])
                else:
                    self.community.append(self.deck.pop())
            contenders = [pid for pid in self.players if pid not in self.folded]
            ranked = {pid: poker_best_hand(self.hands[pid] + self.community) for pid in contenders}
            best = max(ranked.values())
            winners = [pid for pid, rank in ranked.items() if rank == best]
            hand_label = poker_hand_name(best)
        elif forced_winner is not None:
            winners = [forced_winner]
            hand_label = "Everyone else folded"
        else:
            winners = []
            hand_label = "Cancelled"

        if reason:
            for user_id, contributed in self.total_contributions.items():
                if contributed:
                    user = bot.get_user(user_id) or discord.Object(id=user_id)
                    save_balance(
                        self.guild_id, user,
                        get_balance(self.guild_id, user_id) + contributed
                    )
        elif winners:
            share, remainder = divmod(self.pot, len(winners))
            for index, user_id in enumerate(winners):
                payout = share + (1 if index < remainder else 0)
                user = bot.get_user(user_id) or discord.Object(id=user_id)
                save_balance(self.guild_id, user, get_balance(self.guild_id, user_id) + payout)

        channel = bot.get_channel(self.channel_id)
        if channel:
            if winners:
                winner_text = ", ".join(f"<@{pid}>" for pid in winners)
                description = (
                    f"**Winner(s):** {winner_text}\n"
                    f"**Hand:** {hand_label}\n"
                    f"**Pot awarded:** {self.pot:,} {TOKEN_EMOJI}\n"
                    f"**Community cards:** {poker_cards_text(self.community)}"
                )
            else:
                description = reason or "The hand was cancelled."
            await channel.send(embed=discord.Embed(
                title=f"🏆 Poker — Table #{self.table_id} Result",
                description=description,
                color=discord.Color.gold()
            ))

        with db() as conn:
            conn.execute(
                "UPDATE poker_tables SET status='finished' WHERE id=?",
                (self.table_id,)
            )
        await poker_refresh_table(self.table_id)


class PokerCommands(app_commands.Group):
    pass


poker_group = app_commands.Group(name="poker", description="Play Texas Hold'em poker for casino tokens.")


@poker_group.command(name="table", description="Create a public poker table with a Join button.")
@app_commands.describe(big_blind="Big blind amount; the small blind is automatically half.")
@staff_only()
async def poker_table(interaction: discord.Interaction, big_blind: app_commands.Range[int, 2, 1_000_000_000]):
    if not await require_guild(interaction):
        return
    if big_blind % 2:
        await interaction.response.send_message(
            "The big blind must be an even number so the small blind is exactly half.",
            ephemeral=True
        )
        return
    with db() as conn:
        cursor = conn.execute("""
            INSERT INTO poker_tables (guild_id, channel_id, message_id, big_blind, status, created_at)
            VALUES (?, ?, 0, ?, 'waiting', ?)
        """, (
            interaction.guild_id, interaction.channel_id, big_blind,
            datetime.now(timezone.utc).isoformat()
        ))
        table_id = cursor.lastrowid

    await interaction.response.send_message(
        embed=poker_table_embed(table_id),
        view=PokerLobbyView(table_id)
    )
    message = await interaction.original_response()
    with db() as conn:
        conn.execute("UPDATE poker_tables SET message_id=? WHERE id=?", (message.id, table_id))
    await interaction.followup.send(f"Created poker table `#{table_id}`.", ephemeral=True)


@poker_group.command(name="start", description="Start a waiting poker table.")
@app_commands.describe(table_id="Poker table number")
@staff_only()
async def poker_start(interaction: discord.Interaction, table_id: app_commands.Range[int, 1, 2_147_483_647]):
    if not await require_guild(interaction):
        return
    table, players = poker_get_table(table_id, interaction.guild_id)
    if not table or table["status"] != "waiting":
        await interaction.response.send_message("That waiting poker table wasn't found.", ephemeral=True)
        return
    if len(players) < 2:
        await interaction.response.send_message("At least 2 players are required to start poker.", ephemeral=True)
        return
    big_blind = int(table["big_blind"])
    insufficient = [pid for pid in players if get_balance(interaction.guild_id, pid) < big_blind]
    if insufficient:
        await interaction.response.send_message(
            "These players need at least the big blind to play: " +
            ", ".join(f"<@{pid}>" for pid in insufficient),
            ephemeral=True
        )
        return

    # Charge blinds before dealing. Seat 1 posts the small blind; seat 2 posts the big blind.
    small_blind = big_blind // 2
    for index, user_id in enumerate(players[:2]):
        blind = small_blind if index == 0 else big_blind
        user = interaction.guild.get_member(user_id) or discord.Object(id=user_id)
        save_balance(interaction.guild_id, user, get_balance(interaction.guild_id, user_id) - blind)

    with db() as conn:
        conn.execute("UPDATE poker_tables SET status='playing' WHERE id=?", (table_id,))
    game = PokerGame(table_id, interaction.guild_id, interaction.channel_id, players, big_blind)
    game.pot = small_blind + big_blind
    game.total_contributions[players[0]] = small_blind
    game.total_contributions[players[1]] = big_blind
    game.current_bets[players[0]] = small_blind
    game.current_bets[players[1]] = big_blind
    game.current_bet = big_blind
    game.turn_index = 2 % len(players)
    POKER_GAMES[table_id] = game

    await interaction.response.send_message(
        f"♠️ Poker table `#{table_id}` is starting! Blinds collected: "
        f"**{small_blind:,}/{big_blind:,} {TOKEN_EMOJI}**. Check your DMs for your cards."
    )
    await poker_refresh_table(table_id)
    if not await game.send_private_hands():
        await game.finish_hand(reason="A player has DMs disabled or could not be reached. All blinds have been refunded.")
        return
    await game.send_turn()


@poker_group.command(name="view", description="View a poker table.")
@app_commands.describe(table_id="Poker table number")
async def poker_view(interaction: discord.Interaction, table_id: app_commands.Range[int, 1, 2_147_483_647]):
    if not await require_guild(interaction):
        return
    table, _ = poker_get_table(table_id, interaction.guild_id)
    if not table:
        await interaction.response.send_message("That poker table wasn't found.", ephemeral=True)
        return
    view = PokerLobbyView(table_id) if table["status"] == "waiting" else None
    await interaction.response.send_message(embed=poker_table_embed(table_id), view=view)


@poker_group.command(name="close", description="Close a waiting poker table.")
@app_commands.describe(table_id="Poker table number")
@staff_only()
async def poker_close(interaction: discord.Interaction, table_id: app_commands.Range[int, 1, 2_147_483_647]):
    if not await require_guild(interaction):
        return
    table, _ = poker_get_table(table_id, interaction.guild_id)
    if not table or table["status"] != "waiting":
        await interaction.response.send_message("Only a waiting poker table can be closed.", ephemeral=True)
        return
    with db() as conn:
        conn.execute("UPDATE poker_tables SET status='closed' WHERE id=?", (table_id,))
    await interaction.response.send_message(f"🔴 Poker table `#{table_id}` is closed.")
    await poker_refresh_table(table_id)


bot.tree.add_command(poker_group)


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
