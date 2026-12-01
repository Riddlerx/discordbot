import os
import re
import logging
import io
import asyncio
import aiohttp
from typing import Optional, Dict
from collections import OrderedDict
import discord
from discord.ext import commands
from google import genai
from google.genai import types
import edge_tts
import time

logger = logging.getLogger("discordbot.ai_chat")

class AIChat(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.api_key = os.getenv("GEMINI_API_KEY")
        self.tavily_key = os.getenv("TAVILY_API_KEY")  # optional; falls back to free keyless mode
        # Google deprecated gemini-2.5-flash (requests auto-route to gemini-3.5-flash-lite
        # from Dec 1, 2026) and gemini-3.5-flash (auto-routes to gemini-3.6-flash),
        # so the list now uses current models.
        # Note: Gemini 3.x models have a Search Grounding quota of 0 on the free tier;
        # gemini-2.5-flash-lite is kept last as a legacy Search Grounding fallback.
        self.models = [
            "gemini-3.6-flash",       # Current quality model (replacement for 3.5-flash)
            "gemini-3.5-flash-lite",  # Google's official replacement for 2.5-flash
            "gemini-3.1-flash-lite",  # High chat quota, fast fallback
            "gemini-2.5-flash-lite"   # Legacy Search Grounding fallback
        ]
        # Fast, cheap model for low-latency tasks (Smart Say)
        self.fast_model = "gemini-3.1-flash-lite"
        
        # Simple LRU cache for responses
        self.cache: Dict[str, str] = OrderedDict()
        self.cache_max_size = 50

        # Chat histories are isolated by server, channel and user.
        self.chat_histories: Dict[tuple[int, int, int], list] = {}
        self.history_max_length = 20 # 10 turns (user + model)

        if self.api_key:
            self.client = genai.Client(api_key=self.api_key)
            self.common_config = {
                "system_instruction": (
                    "You are a helpful, friendly, and slightly witty AI assistant in a Discord server. "
                    "Your personality is engaging and helpful. Use Discord markdown formatting effectively. "
                    "When asked about a World of Warcraft (WoW) character, player, or stats, "
                    "you MUST use the 'lookup_wow_character' tool. If the data shows they are undergeared "
                    "or have low progress, feel free to give them a friendly, witty roast or tease them about it. "
                    "When asked about the WoW Token price, use the 'lookup_wow_token' tool. "
                    "For general real-time information like weather, news, or current events, use the 'web_search' tool. "
                    "Do NOT tell the user you are going to search; just use the tools and wait for results. "
                    "Provide a detailed and engaging final answer based on the tools' output. "
                    "Respond in the same language as the user."
                ),
                "temperature": 0.8,
                "max_output_tokens": 4096,
            }
            # All tools are regular function calls now, so they can be combined
            # in a single config (Google Search grounding could not be combined
            # with other tools, which is why there used to be two configs).
            self.config = types.GenerateContentConfig(
                **self.common_config,
                tools=[self.lookup_wow_character, self.lookup_wow_token, self.web_search]
            )
            logger.info(
                "Gemini AI configured with WoW and web_search tools (Tavily: %s).",
                "API key" if self.tavily_key else "keyless fallback",
            )
        else:
            logger.warning("GEMINI_API_KEY not found. AI chat will be disabled.")

        self._session: Optional[aiohttp.ClientSession] = None  # shared HTTP session

    def __deepcopy__(self, memo):
        """Keep the google-genai SDK from cloning the cog.

        generate_content() deep-copies GenerateContentConfig on every call,
        which would deep-copy these bound tool methods and with them the whole
        cog (bot, aiohttp session, asyncio tasks) — crashing with
        "cannot pickle '_asyncio.TaskStepMethWrapper' object". Tools must call
        the live cog anyway, so share self instead of cloning it.
        """
        memo[id(self)] = self
        return self

    async def cog_load(self):
        self._session = aiohttp.ClientSession()

    async def cog_unload(self):
        if self._session and not self._session.closed:
            await self._session.close()

    async def cog_check(self, ctx: commands.Context) -> bool:
        """Restrict AI commands to one text channel per guild."""
        if ctx.guild is None:
            await ctx.send("\u274c AI commands can only be used in a server.")
            return False

        # Default to 'ai_chat' if not specified in environment
        ai_channel_name = os.getenv("AI_TEXT_CHANNEL", "ai_chat")

        if isinstance(ctx.channel, discord.TextChannel) and ctx.channel.name == ai_channel_name:
            return True

        await ctx.send(f"\u274c AI commands can only be used in the #{ai_channel_name} channel.")
        return False

    async def lookup_wow_token(self) -> str:
        """
        Get the current WoW Token price in gold for all major regions (US, EU, KR, TW).
        Use this tool whenever a user asks for the WoW Token price.
        """
        logger.info("Tool Call: lookup_wow_token()")
        wow_cog = self.bot.get_cog("WoW")
        if not wow_cog:
            return "WoW tools are currently unavailable."
        return await wow_cog.get_wow_token_prices(self._session)

    async def lookup_wow_character(self, name: str, realm: Optional[str] = None) -> str:
        """
        Lookup a World of Warcraft character's stats, level, class, and progress.
        Use this tool whenever a user mentions a WoW character name or asks for stats.
        
        Args:
            name: The character's name.
            realm: The character's realm (server). Optional.
        """
        logger.info("Tool Call: lookup_wow_character")
        wow_cog = self.bot.get_cog("WoW")
        if not wow_cog:
            return "WoW lookup tool is currently unavailable."

        # Common realms in the user's region (OCE) and major US servers
        common_realms = ["nagrand", "saurfang", "frostmourne", "barthilas", "jubeithos", "gundrak", "khazgoroth", "amanthul", "area52", "illidan"]
        
        realms_to_try = []
        if realm:
            clean_realm = realm.lower().replace(" ", "").replace("'", "")
            realms_to_try.append(clean_realm)
            # If specified realm is not in common list, add common ones as fallback
            if clean_realm not in common_realms:
                realms_to_try.extend(common_realms)
        else:
            realms_to_try = common_realms

        # Reuse the shared session instead of creating a new one per tool call
        session = self._session
        for r in realms_to_try:
            try:
                profile = await wow_cog.get_character_profile(session, name, r)
                if not profile:
                    continue

                keys, raid, score = await wow_cog.get_vault_data(session, name, r)
                
                char_class = profile.get("character_class", {}).get("name", "Unknown")
                level = profile.get("level", 0)
                ilvl = profile.get("equipped_item_level", 0)
                guild = profile.get("guild", {}).get("name", "No Guild")
                
                return (
                    f"Found on Realm: {profile['realm']['name']}\n"
                    f"Name: {profile['name']}\n"
                    f"Level: {level}\n"
                    f"Class: {char_class}\n"
                    f"Item Level: {ilvl}\n"
                    f"Guild: {guild}\n"
                    f"M+ Score: {score}\n"
                    f"Weekly Vault: Keys({keys[0]}/{keys[1]}/{keys[2]}), Raid({'/'.join(raid)})"
                )
            except Exception as e:
                logger.warning("WoW character lookup failed (%s)", type(e).__name__)
                continue
        
        return f"Character '{name}' was not found on any common realms. Please specify the realm (e.g., 'Name-Realm')."

    async def web_search(self, query: str) -> str:
        """
        Search the web for current, real-time information such as weather, news,
        live scores, prices, or anything that may have changed recently.
        Use this whenever the user asks about current events or real-time data.

        Args:
            query: The search query to look up on the web.
        """
        logger.info("Tool Call: web_search")
        if not self._session:
            return "Web search is unavailable right now. Please try again later."

        # Use the user's Tavily key if set, otherwise Tavily's free keyless mode
        headers = {"Authorization": f"Bearer {self.tavily_key}"} if self.tavily_key else {"X-Tavily-Access-Mode": "keyless"}
        payload = {
            "query": query,
            "search_depth": "basic",
            "max_results": 5,
        }

        try:
            async with self._session.post(
                "https://api.tavily.com/search",
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status != 200:
                    logger.warning("Tavily search failed (%d)", resp.status)
                    return "Web search failed. Please try again later."
                data = await resp.json()
        except Exception as e:
            logger.warning("Tavily search error (%s)", type(e).__name__)
            return "Web search failed. Please try again later."

        results = data.get("results") or []
        if not results:
            return "No web search results found."

        lines = []
        for r in results:
            title = r.get("title", "Untitled")
            url = r.get("url", "")
            content = (r.get("content") or "").strip()
            lines.append(f"- {title}\n  URL: {url}\n  {content}")
        return "Web search results:\n" + "\n".join(lines)

    def _chunk_text(self, text: str, limit: int = 1990) -> list[str]:
        """Safely split long messages without cutting words in half."""
        chunks = []
        while len(text) > limit:
            split_idx = text.rfind('\n', 0, limit)
            if split_idx == -1:
                split_idx = text.rfind(' ', 0, limit)
                if split_idx == -1:
                    split_idx = limit
            chunks.append(text[:split_idx])
            text = text[split_idx:].lstrip()
        if text:
            chunks.append(text)
        return chunks

    @staticmethod
    def _history_key(ctx: commands.Context) -> tuple[int, int, int]:
        return ctx.guild.id, ctx.channel.id, ctx.author.id

    async def _call_gemini(
        self, prompt: str, history_key: tuple[int, int, int] | None = None, image_parts: Optional[list] = None
    ) -> str:
        """Call the Gemini API with model fallback logic."""
        if history_key is None:
            cache_key = prompt.strip().lower()
            if cache_key in self.cache:
                logger.info("Gemini cache hit")
                val = self.cache.pop(cache_key)
                self.cache[cache_key] = val
                return val

        # Build contents array with history
        history = self.chat_histories.setdefault(history_key, []) if history_key is not None else []
        contents = list(history)
        
        user_parts = [{"text": prompt}]
        if image_parts:
            user_parts.extend(image_parts)
            
        contents.append({"role": "user", "parts": user_parts})

        # Try models in order
        quota_errors = 0
        for i, model_name in enumerate(self.models):
            logger.debug("Calling Gemini model %s", model_name)
            try:
                response = await self.client.aio.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=self.config
                )
                
                if not response.text:
                    continue
                
                if history_key is not None:
                    # An in-flight request must not restore history cleared by !forget.
                    if self.chat_histories.get(history_key) is history:
                        history.append({"role": "user", "parts": [{"text": prompt}]})
                        history.append({"role": "model", "parts": [{"text": response.text}]})
                        del history[:-self.history_max_length]
                else:
                    self.cache[cache_key] = response.text
                    if len(self.cache) > self.cache_max_size:
                        self.cache.popitem(last=False)
                        
                return response.text

            except Exception as e:
                err_msg = str(e).upper()
                if "429" in err_msg or "RESOURCE_EXHAUSTED" in err_msg or "QUOTA" in err_msg:
                    quota_errors += 1
                    logger.warning("%s quota exhausted", model_name)
                    if i < len(self.models) - 1:
                        await asyncio.sleep(2)
                    continue # Try next model
                
                if i == len(self.models) - 1:
                    logger.warning("Final error calling %s (%s)", model_name, type(e).__name__)
                    raise APIError() from None
                
                logger.warning("Error calling %s (%s)", model_name, type(e).__name__)
                continue 
        
        if quota_errors == len(self.models):
            raise APIError(quota_exhausted=True)
        return "I'm sorry, I couldn't generate a response."

    async def _expand_prompt(self, user_prompt: str) -> str:
        """Use Gemini to expand a simple prompt into a highly descriptive image generation prompt."""
        if not self.api_key:
            return user_prompt

        system_instruction = (
            "You are an expert AI image generation prompt engineer. "
            "Expand the user's simple request into a highly detailed, descriptive, visually stunning prompt "
            "specifically optimized for the Flux image generation model. "
            "Focus on artistic composition, cinematic lighting, intricate textures, and specific artistic styles "
            "(e.g., hyper-realistic digital art, detailed anime key visual, oil painting). "
            "Describe the subjects, their environment, the mood, and the camera angle. "
            "Keep the expansion to 2-3 sentences. Return ONLY the expanded prompt text."
        )
        try:
            # Try models in order
            for model_name in self.models:
                try:
                    response = await self.client.aio.models.generate_content(
                        model=model_name,
                        contents=user_prompt,
                        config=types.GenerateContentConfig(
                            system_instruction=system_instruction,
                            temperature=0.8,
                            max_output_tokens=200
                        )
                    )
                    if response.text:
                        expanded = response.text.strip()
                        return expanded
                except Exception as e:
                    logger.warning("Failed to expand prompt with %s (%s)", model_name, type(e).__name__)
                    continue
        except Exception as e:
            logger.warning("Failed to expand prompt using Gemini (%s)", type(e).__name__)
        
        return user_prompt

    @commands.command(name="draw")
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def draw(self, ctx, *, prompt: str = None):
        """Generate an image from a text prompt using AI."""
        if not prompt:
            await ctx.send("⚠️ Please provide a prompt. Example: `!draw A cybernetic dragon.`")
            return

        started = time.perf_counter()
        async with ctx.typing():
            try:
                import aiohttp
                from urllib.parse import quote

                # Expand simple prompts with Gemini to get detailed descriptions
                expanded_prompt = await self._expand_prompt(prompt)

                encoded_prompt = quote(expanded_prompt)
                # Using Flux model on Pollinations for much higher quality
                url = f"https://image.pollinations.ai/prompt/{encoded_prompt}?width=1024&height=1024&nologo=true&model=flux"

                async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=120)) as resp:
                    if resp.status != 200:
                        logger.error("Pollinations returned status %d", resp.status)
                        await ctx.send("⚠️ Image generation failed. Please try again.")
                        return

                    image_bytes = await resp.read()

                file = discord.File(io.BytesIO(image_bytes), filename="generated_image.png")
                
                description = f"**Prompt:** {prompt}"
                if expanded_prompt != prompt:
                    # Show the expanded version so the user sees the details Gemini added
                    description += f"\n\n*AI interpretation: {expanded_prompt[:150]}...*"

                embed = discord.Embed(
                    title="🎨 AI Generated Image",
                    description=description,
                    color=discord.Color.purple()
                )
                embed.set_image(url="attachment://generated_image.png")
                embed.set_footer(text=f"Requested by {ctx.author.display_name}")
                await ctx.send(embed=embed, file=file)
                logger.info("Image generated in %.2fs", time.perf_counter() - started)

            except asyncio.TimeoutError:
                logger.warning("Image generation timed out after %.2fs", time.perf_counter() - started)
                await ctx.send("⏳ Image generation timed out. Please try again with a simpler prompt.")
            except Exception as e:
                logger.warning("Image generation failed (%s)", type(e).__name__)
                await ctx.send("⚠️ Something went wrong generating the image. Please try again.")

    @draw.error
    async def draw_error(self, ctx, error):
        if isinstance(error, commands.CommandOnCooldown):
            await ctx.send(f"⏳ Please wait {error.retry_after:.1f}s before drawing again.", delete_after=5)
        else:
            self.bot.dispatch("command_error", ctx, error)

    @commands.command(name="ask")
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def ask(self, ctx, *, prompt: str = None):
        """Ask the AI a question. You can also attach images!"""
        if not self.api_key:
            await ctx.send("⚠️ AI chat is not configured. Missing `GEMINI_API_KEY`.")
            return

        if not prompt and not ctx.message.attachments:
            await ctx.send("⚠️ Please provide a prompt or attach an image. Example: `!ask What is in this image?`")
            return
            
        prompt = prompt or "Please describe this image."

        started = time.perf_counter()
        async with ctx.typing():
            try:
                image_parts = []
                for attachment in ctx.message.attachments:
                    if attachment.content_type and attachment.content_type.startswith("image/"):
                        if attachment.size > 5 * 1024 * 1024:
                            await ctx.send(f"⚠️ Image {attachment.filename} is too large (max 5MB). Skipping.")
                            continue
                        
                        image_bytes = await attachment.read()
                        image_parts.append(
                            types.Part.from_bytes(data=image_bytes, mime_type=attachment.content_type)
                        )

                text = await self._call_gemini(prompt, history_key=self._history_key(ctx), image_parts=image_parts)
                logger.info("Gemini returned %d characters in %.2fs", len(text), time.perf_counter() - started)

                # Discord has a 2000 character limit per message
                if len(text) > 1990:
                    chunks = self._chunk_text(text)
                    for chunk in chunks:
                        await ctx.send(chunk)
                else:
                    await ctx.send(text)

            except APIError as e:
                if e.quota_exhausted:
                    await ctx.send("🛑 AI quota reached. Please try again later.")
                else:
                    await ctx.send("⚠️ The AI request failed. Please try again later.")
            except Exception as e:
                logger.warning("AI chat failed after %.2fs (%s)", time.perf_counter() - started, type(e).__name__)
                await ctx.send("⚠️ Something went wrong. Please try again.")

    @ask.error
    async def ask_error(self, ctx, error):
        if isinstance(error, commands.CommandOnCooldown):
            await ctx.send(f"⏳ Please wait {error.retry_after:.1f}s before asking again.", delete_after=5)

    @commands.command(name="forget")
    async def forget(self, ctx):
        """Clear your AI chat history so the AI forgets your previous messages."""
        if self.chat_histories.pop(self._history_key(ctx), None) is not None:
            await ctx.send("🧹 Your AI chat history in this channel was cleared.")
        else:
            await ctx.send("🧹 Your chat history was already empty!")

    @commands.command(name="say")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def say(self, ctx, *, text: str = None):
        """Make the AI speak in your voice channel. Smart: can tell jokes or answer questions!"""
        if not text:
            await ctx.send("⚠️ Please provide some text or a prompt. Example: `!say tell me a joke` or `!say Hello everyone!`")
            return

        if not ctx.author.voice:
            await ctx.send("⚠️ You must be in a voice channel to use this command.")
            return

        async with ctx.typing():
            try:
                # --- Smart Logic: Determine if we should generate content or just repeat ---
                speech_text = text
                
                # If it doesn't look like a forced repeat (not in quotes and not starting with 'repeat')
                if not (text.startswith('"') and text.endswith('"')) and not text.lower().startswith("repeat "):
                    try:
                        # Ask Gemini to decide: Repeat or Generate?
                        system_msg = (
                            "You are a voice assistant. The user wants you to say something in a Discord voice channel. "
                            "If the input is a simple message (like 'Hello', 'I'm back'), just return that exact text. "
                            "If the input is a request (like 'tell me a joke', 'what is the weather'), generate a short, "
                            "friendly, and natural-sounding spoken response (max 2 sentences). "
                            "Return ONLY the text to be spoken. Do not use markdown or emojis."
                        )
                        # Use a fast model for this
                        response = await self.client.aio.models.generate_content(
                            model=self.fast_model,
                            contents=text,
                            config=types.GenerateContentConfig(
                                system_instruction=system_msg,
                                temperature=0.7,
                                max_output_tokens=100
                            )
                        )
                        if response.text:
                            speech_text = response.text.strip()
                    except Exception as ge:
                        logger.warning("Gemini failed for Smart Say, falling back to literal repeat (%s)", type(ge).__name__)

                # Remove 'repeat ' prefix if it was used to force repeat
                if text.lower().startswith("repeat "):
                    speech_text = text[7:]
                elif text.startswith('"') and text.endswith('"'):
                    speech_text = text[1:-1]

                # --- TTS Generation ---
                voice = "en-US-GuyNeural"
                communicate = edge_tts.Communicate(speech_text, voice)
                
                output_file = f"tts_{ctx.guild.id}_{int(time.time())}.mp3"
                await communicate.save(output_file)

                music_cog = self.bot.get_cog("Music")
                if not music_cog:
                    await ctx.send("⚠️ Music system is not available.")
                    if os.path.exists(output_file): os.remove(output_file)
                    return

                vc = ctx.guild.voice_client
                if not vc:
                    try:
                        vc = await ctx.author.voice.channel.connect()
                        # Inform music cog of the connection to avoid recovery conflicts
                        st = music_cog.state(ctx.guild.id)
                        st.last_voice_channel_id = ctx.author.voice.channel.id
                    except Exception as e:
                        logger.warning("TTS voice connection failed (%s)", type(e).__name__)
                        await ctx.send("⚠️ Could not connect to voice.")
                        if os.path.exists(output_file): os.remove(output_file)
                        return

                if vc.is_playing() or vc.is_paused():
                    await music_cog.play(ctx, search=output_file)
                    await ctx.message.add_reaction("🗣️")
                else:
                    def after_playing(error):
                        if error:
                            logger.error("Error playing TTS (%s)", type(error).__name__)
                        if os.path.exists(output_file):
                            try: os.remove(output_file)
                            except: pass

                    # Add reconnect options for extra stability
                    ffmpeg_opts = "-reconnect 1 -reconnect_at_eof 1 -reconnect_streamed 1 -reconnect_delay_max 2"
                    source = await discord.FFmpegOpusAudio.from_probe(output_file, options=ffmpeg_opts)
                    vc.play(source, after=after_playing)
                    await ctx.message.add_reaction("🗣️")

            except Exception as e:
                logger.warning("TTS request failed (%s)", type(e).__name__)
                await ctx.send("⚠️ Failed to generate voice.")
                if 'output_file' in locals() and os.path.exists(output_file):
                    try: os.remove(output_file)
                    except Exception:
                        pass

class APIError(Exception):
    def __init__(self, *, quota_exhausted: bool = False):
        super().__init__()
        self.quota_exhausted = quota_exhausted

async def setup(bot):
    await bot.add_cog(AIChat(bot))
