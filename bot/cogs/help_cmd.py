"""/help: the user-facing command list."""

from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from bot.utils.help_locks import help_with_locks
from bot.utils.parsing import chunk_message

HELP_TEXT = """\
**LastZ Assistant — Commands**

Data is stored **per Discord server + channel**. Commands only work in a server
(DMs unsupported).

```
Admin (server administrators only)
  /admin stats           Datastore stats (this channel; scope:server for all)
  /admin duplicates      List player names stored under several spellings
  /admin rename-player   Move a player's rows to the correct spelling
  /admin name-review     Answer open name suggestions (❓/🔁) for a channel;
                         rescan:true first looks for duplicates and renames
  /data delete           Permanently delete this channel's (or server's) data;
                         channel: picks another one, even a deleted channel
  /data export           Download this channel's (or server's) data as CSV/JSON

Setup (Manage Server)
  /setup                 Show settings; trivia_channel: sets the trivia channel
                         (trivia only there; /add and /ingest refused there)
                         report_channel: where the bot posts notices
                         report_visibility: /report replies private (default)
                         or public
                         default_week: current or last week when none given
                         state: your state's number, to estimate season dates
                         season + season_start: the real date, if you know it

Add / Ingest
  /add versus       Add Versus Points for a player
  /add tech         Add Tech Contribution for a player
  /add arena        Add Arena Power for a player
  /add kills        Add total Kills for a player
  /add general      Add HQ Level and Power
  /ingest image     OCR up to 10 images on this command
  /ingest zip       OCR every image in a .zip (up to 50)
  /ingest batch     Collect images/zips from messages that @mention the bot
                    (20; 50 with zips); finish with `@LastZ Assistant done`
  /ingest text      Ingest pasted CSV/text rows

Reports (only you see them until you press Share, unless /setup says public)
  /report week      Weekly summary — all players
  /report player    Player history + chart
  /report versus    Versus Points leaderboard
  /report tech      Tech Contribution leaderboard
  /report trend     Multi-week metric trends
  /report growth    Top/bottom 15 growth + full .csv file
  /report leaderboard  Ranked list (optional limit) + chart
  /report roadmap   One player's growth plan: gaps, what to do now, targets
                    (private until you share it; uses /detailed data)

Detailed player stats (players and whole alliances; private until you share)
  /detailed help       How to upload one player or an alliance; the reports
  /detailed import     Read Details screenshots: a .zip or one picture
  /detailed player     One player's power by week, growth and rank
  /detailed top        Top players in one category
  /detailed leaderboard  Players ranked by permanent and total power, and each part
  /detailed growth     Who gained the most
  /detailed trend      One category over time
  /detailed alliances  Alliances side by side
  /detailed rename     Correct a misread name (Administrator)

Report scope (same server only — never cross-server)
  Every /report except roadmap requires **scope**:
    • Select Channels — picker of channels that have ingested data
    • All Channels — every channel with data in this server
  Optional channel / channel2 / channel3 skip the picker (shortcut).
  Multi-channel reports show a Channel column (#name).
  Player values are not summed across channels; each row stays separate.
  Charts are omitted when more than one channel is included.

Planner
  /planner          Link the territory and SvS planner web apps
  /planner plan:    Share a plan (paste a link from either planner's Share link button)

Trivia (multiple choice; answer with the buttons)
  /trivia start     Start a match in this channel
                    mode:Cross-server opens it to other servers for 45s (Command)
  /trivia join      Join the open cross-server match from this channel
  /trivia stop      Stop the match here (a cross-server match goes on elsewhere)
  /trivia leaderboard  All-time scores (scope:Cross-server for every server)
  /trivia settings  Cross-server play on/off (Manage Server)
  /trivia reset     Delete this server's trivia scores (Administrator)

Help
  /help             Show this command list
  /premium          This server's plan, weekly screenshot use, and what each plan includes;
                    admins (Manage Server) can start the free 14-day Command trial there
  /redeem           Redeem a gift code for this server (Manage Server)
```

Week args accept `YYYY-MM-DD`, `current`, or `last` (normalized to Sunday).
Weeks start at the game's Sunday reset (02:00 UTC: 9 PM EST / 10 PM EDT Saturday).
Discord allows ~10 attachments per message; use `/ingest zip` or `/ingest batch`
for larger sets. Zip uploads are bound by your server's file size limit.

Every image import needs a **dataset**: versus, tech, general, arena or kills.
Power comes from General (member cards); the in-game Power leaderboard isn't imported.
Lookalike screens: General vs Arena (member cards).
Values that lost their K/M/B (65.4 for 65.4M) or Power under 1M are not saved (⚠️).
The bot flags (🚩) likely mistakes: Arena Power above total Power in the same week
(misread) or equal to it for many players (mix-up), Power collapsing or jumping
5x+ week over week (e.g. a dropped decimal), or Kills going down or jumping 5x+.
Misread names are saved under the stored player's spelling (🔤). On Alliance and
Command, close misspellings are matched too; unsure ones (❓) get buttons for the
uploader or an admin, and `/admin name-review` lists the open ones (🧹 including
duplicates and renames found in a channel's older data).
"""


class HelpCmd(commands.Cog):
    """User-facing command help (`/help`)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="help", description="List bot slash commands")
    async def help_slash(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        text = await help_with_locks(interaction, HELP_TEXT, self.bot.tree.walk_commands())
        text += (
            "\n\nTrivia questions marked \"via Open Trivia DB\" come from "
            "<https://opentdb.com>, edited and used under CC BY-SA 4.0 "
            "(<https://creativecommons.org/licenses/by-sa/4.0/>)."
            "\n\nQuestions or a bug? Ask in our support server's #help channel."
        )
        chunks = list(chunk_message(text, limit=1900))
        for chunk in chunks[:-1]:
            await interaction.followup.send(chunk, ephemeral=True)
        await interaction.followup.send(chunks[-1], ephemeral=True, view=support_view(self.bot))


def support_view(bot: commands.Bot) -> discord.ui.View:
    """A link button to the support server."""
    view = discord.ui.View()
    view.add_item(
        discord.ui.Button(label="Support server", url=bot.settings.support_url, emoji="💬")  # type: ignore[attr-defined]
    )
    return view


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(HelpCmd(bot))
