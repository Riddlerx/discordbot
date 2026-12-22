"""Shared account check and private delivery for bot management commands."""

import discord

# Same account that manages WoW booster tracking; server roles don't grant access.
OWNER_ID = 692434522532479127


def owner_only(ctx):
    return ctx.author.id == OWNER_ID


async def send_private(ctx, **kwargs):
    try:
        await ctx.author.send(**kwargs)
    except discord.HTTPException:
        await ctx.send("I couldn't DM you. Enable direct messages or message me directly.", delete_after=15)
