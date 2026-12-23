import json
import os
import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
CONFIG_FILE = "configs.json"
STATUS_FILE = "status.json"

ISSUE_LABELS = [
    ("bug", "Баг / поломка", "Что-то не работает или работает криво", "🐛"),
    ("enhancement", "Идея / улучшение", "Предложение по новой фиче", "💡"),
    ("question", "Вопрос", "Нужно что-то уточнить", "❓"),
    ("documentation", "Документация", "Ошибка или нехватка инфы в доках", "📄"),
    ("help wanted", "Нужна помощь", "Задача, где нужна подмога", "🆘"),
]


# --- Сохранение / загрузка настроек серверов ---
def load_configs() -> dict:
    if not os.path.exists(CONFIG_FILE):
        return {}
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(guild_id: int, data: dict):
    configs = load_configs()
    configs[str(guild_id)] = data
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(configs, f, ensure_ascii=False, indent=2)


def get_config(guild_id: int) -> dict | None:
    return load_configs().get(str(guild_id))


# --- Сохранение / загрузка статуса ---
def save_status(text: str):
    with open(STATUS_FILE, "w", encoding="utf-8") as f:
        json.dump({"text": text}, f, ensure_ascii=False)


def load_status() -> str:
    if not os.path.exists(STATUS_FILE):
        return ""
    with open(STATUS_FILE, "r", encoding="utf-8") as f:
        return json.load(f).get("text", "")


def is_admin(interaction: discord.Interaction) -> bool:
    return (
        interaction.guild is not None
        and isinstance(interaction.user, discord.Member)
        and interaction.user.guild_permissions.administrator
    )


def has_access(interaction: discord.Interaction, cfg: dict) -> bool:
    allowed_ids = cfg.get("allowed_role_ids", [])
    if not allowed_ids:
        return True
    if not isinstance(interaction.user, discord.Member):
        return False
    return any(role.id in allowed_ids for role in interaction.user.roles)


def gh_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


async def fetch_repo_stats(cfg: dict) -> dict:
    url = f"https://api.github.com/repos/{cfg['repo']}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=gh_headers(cfg["github_token"])) as resp:
            resp.raise_for_status()
            return await resp.json()


async def fetch_latest_release(cfg: dict) -> dict | None:
    url = f"https://api.github.com/repos/{cfg['repo']}/releases/latest"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=gh_headers(cfg["github_token"])) as resp:
            if resp.status == 404:
                return None
            resp.raise_for_status()
            return await resp.json()


def build_stats_embed(data: dict) -> discord.Embed:
    embed = discord.Embed(
        title=f"Статистика {data['full_name']}",
        url=data["html_url"],
        color=discord.Color.blurple(),
    )
    embed.add_field(name="⭐ Звёзды", value=str(data["stargazers_count"]), inline=True)
    embed.add_field(name="🍴 Форки", value=str(data["forks_count"]), inline=True)
    embed.add_field(name="🐛 Открытые issues", value=str(data["open_issues_count"]), inline=True)
    embed.add_field(name="🕒 Последний пуш", value=data["pushed_at"][:10], inline=False)
    return embed


# --- Кнопка перехода на релиз ---
class ReleaseView(discord.ui.View):
    def __init__(self, url: str):
        super().__init__(timeout=None)
        self.add_item(
            discord.ui.Button(
                label="Открыть на GitHub",
                style=discord.ButtonStyle.link,
                url=url,
            )
        )


async def create_github_issue(
    interaction: discord.Interaction,
    cfg: dict,
    title: str,
    body: str,
    label: str,
):
    await interaction.response.defer(thinking=True, ephemeral=True)
    url = f"https://api.github.com/repos/{cfg['repo']}/issues"
    payload = {
        "title": title,
        "body": f"{body}\n\n*Создано из Discord: {interaction.user}*",
        "labels": [label],
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(
            url, headers=gh_headers(cfg["github_token"]), json=payload
        ) as resp:
            if resp.status == 201:
                data = await resp.json()
                embed = discord.Embed(
                    title="Обращение отправлено!",
                    description=f"**[{data['title']}]({data['html_url']})**",
                    color=discord.Color.green(),
                )
                embed.add_field(name="Метка", value=f"`{label}`", inline=True)
                embed.add_field(name="Репозиторий", value=f"`{cfg['repo']}`", inline=True)
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                text = await resp.text()
                await interaction.followup.send(
                    f"Ошибка GitHub ({resp.status}): ```{text[:500]}```",
                    ephemeral=True,
                )


# --- Форма создания Issue (после выбора метки) ---
class IssueModal(discord.ui.Modal):
    def __init__(self, label: str, label_name: str):
        super().__init__(title=f"Новый Issue: {label_name}"[:45])
        self.label = label

        self.issue_title = discord.ui.TextInput(
            label="Заголовок (коротко о сути)",
            placeholder="Например: Вылетает при нажатии на кнопку",
            style=discord.TextStyle.short,
            max_length=150,
            required=True,
        )
        self.issue_body = discord.ui.TextInput(
            label="Подробное описание",
            placeholder="Опиши шаги, как повторить баг, или распиши свою идею...",
            style=discord.TextStyle.paragraph,
            max_length=2000,
            required=True,
        )
        self.add_item(self.issue_title)
        self.add_item(self.issue_body)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Эта форма работает только на сервере.", ephemeral=True
            )
            return
        cfg = get_config(interaction.guild_id)
        if not cfg:
            await interaction.response.send_message(
                "Бот ещё не настроен. Попроси админа прописать `/setup`.",
                ephemeral=True,
            )
            return
        if not has_access(interaction, cfg):
            await interaction.response.send_message(
                "У тебя нет нужной роли для создания Issue.", ephemeral=True
            )
            return

        await create_github_issue(
            interaction,
            cfg,
            self.issue_title.value.strip(),
            self.issue_body.value.strip(),
            self.label,
        )


# --- Выпадающий список меток ---
class LabelSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(
                label=name,
                value=value,
                description=desc,
                emoji=emoji,
            )
            for value, name, desc, emoji in ISSUE_LABELS
        ]
        super().__init__(
            placeholder="Выбери тип обращения...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        selected_value = self.values[0]
        selected_name = next(
            (name for value, name, _, _ in ISSUE_LABELS if value == selected_value),
            selected_value,
        )
        await interaction.response.send_modal(
            IssueModal(label=selected_value, label_name=selected_name)
        )


class LabelSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(LabelSelect())


# --- Постоянная панель с кнопкой в канале ---
class IssuePanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Создать обращение (Issue)",
        style=discord.ButtonStyle.primary,
        emoji="📝",
        custom_id="mecta_create_issue_btn",
    )
    async def create_issue_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Эта кнопка работает только на сервере.", ephemeral=True
            )
            return
        cfg = get_config(interaction.guild_id)
        if not cfg:
            await interaction.response.send_message(
                "Бот ещё не настроен. Админ должен ввести `/setup`.",
                ephemeral=True,
            )
            return
        if not has_access(interaction, cfg):
            await interaction.response.send_message(
                "У тебя нет нужной роли для создания Issue.", ephemeral=True
            )
            return

        await interaction.response.send_message(
            "**Шаг 1 из 2:** выбери, про что твоё обращение:",
            view=LabelSelectView(),
            ephemeral=True,
        )


# --- Всплывающая форма настройки (Modal) ---
class SetupModal(discord.ui.Modal, title="Настройка GitHub-бота"):
    github_token = discord.ui.TextInput(
        label="GitHub Token (PAT)",
        placeholder="github_pat_... или ghp_...",
        style=discord.TextStyle.short,
        required=True,
    )
    repo = discord.ui.TextInput(
        label="Репозиторий (владелец/название)",
        placeholder="IO-Lumi/Mecta",
        style=discord.TextStyle.short,
        required=True,
    )
    workflow = discord.ui.TextInput(
        label="Файл сборки (GitHub Actions)",
        default="build.yml",
        style=discord.TextStyle.short,
        required=True,
    )
    role_ids = discord.ui.TextInput(
        label="ID ролей через запятую (0 = всем)",
        default="0",
        style=discord.TextStyle.short,
        required=False,
    )

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Настраивать бота можно только на сервере.", ephemeral=True
            )
            return

        raw = self.role_ids.value.strip()
        if not raw or raw == "0":
            allowed_ids = []
        else:
            parts = [p.strip() for p in raw.split(",") if p.strip()]
            if not all(p.isdigit() for p in parts):
                await interaction.response.send_message(
                    "ID ролей должны быть числами через запятую (или 0 для всех). Попробуй снова через `/setup`.",
                    ephemeral=True,
                )
                return
            allowed_ids = [int(p) for p in parts]

        existing = get_config(interaction.guild_id) or {}
        existing.update(
            {
                "github_token": self.github_token.value.strip(),
                "repo": self.repo.value.strip(),
                "workflow": self.workflow.value.strip(),
                "allowed_role_ids": allowed_ids,
            }
        )
        save_config(interaction.guild_id, existing)

        roles_info = ", ".join(f"`{r}`" for r in allowed_ids) if allowed_ids else "все участники"
        await interaction.response.send_message(
            f"Готово! Бот настроен на репозиторий `{self.repo.value.strip()}`.\n"
            f"Доступ: {roles_info}.\n"
            f"Теперь можешь кинуть панель с кнопкой через `/panel`, настроить авто-посты через `/monitoring`, а также использовать `/issue`, `/build`, `/stats` и `/status`.",
            ephemeral=True,
        )


# --- Кнопка под приветственным сообщением ---
class SetupView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Настроить бота",
        style=discord.ButtonStyle.success,
        custom_id="mecta_setup_button",
    )
    async def open_setup(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        if not interaction.guild:
            await interaction.response.send_message(
                "Эта кнопка работает только на сервере.", ephemeral=True
            )
            return
        if not is_admin(interaction):
            await interaction.response.send_message(
                "Настраивать бота может только админ сервера.", ephemeral=True
            )
            return
        await interaction.response.send_modal(SetupModal())


# --- Инициализация ---
intents = discord.Intents.default()
bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)


# --- Фоновые задачи мониторинга ---
@tasks.loop(hours=24)
async def daily_stats():
    configs = load_configs()
    for guild_id_str, cfg in configs.items():
        channel_id = cfg.get("stats_channel_id")
        if not channel_id or not cfg.get("repo") or not cfg.get("github_token"):
            continue
        channel = bot.get_channel(channel_id)
        if not channel:
            continue
        try:
            data = await fetch_repo_stats(cfg)
            await channel.send(embed=build_stats_embed(data))
        except Exception as e:
            print(f"[daily_stats] Ошибка для сервера {guild_id_str}: {e}")


@tasks.loop(minutes=5)
async def check_releases():
    configs = load_configs()
    for guild_id_str, cfg in configs.items():
        channel_id = cfg.get("release_channel_id")
        if not channel_id or not cfg.get("repo") or not cfg.get("github_token"):
            continue
        try:
            release = await fetch_latest_release(cfg)
            if not release:
                continue

            tag = release["tag_name"]
            if tag == cfg.get("last_release_tag"):
                continue

            cfg["last_release_tag"] = tag
            save_config(int(guild_id_str), cfg)

            channel = bot.get_channel(channel_id)
            if not channel:
                continue

            role_id = cfg.get("release_role_id")
            mention = f"<@&{role_id}>\n" if role_id else ""
            name = release.get("name") or tag
            body = (release.get("body") or "- Патч-ноут не указан.").strip()
            if len(body) > 1500:
                body = body[:1500] + "\n..."

            text = f"{mention}**Новая версия {name}**\n\n{body}"
            await channel.send(
                content=text,
                view=ReleaseView(release["html_url"]),
                allowed_mentions=discord.AllowedMentions(roles=True),
            )
        except Exception as e:
            print(f"[check_releases] Ошибка для сервера {guild_id_str}: {e}")


@daily_stats.before_loop
@check_releases.before_loop
async def before_monitoring_loops():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    bot.add_view(SetupView())
    bot.add_view(IssuePanelView())
    await tree.sync()

    saved = load_status()
    if saved:
        await bot.change_presence(activity=discord.Game(name=saved))

    if not daily_stats.is_running():
        daily_stats.start()
    if not check_releases.is_running():
        check_releases.start()

    print(f"Бот запущен как {bot.user}")


@bot.event
async def on_guild_join(guild: discord.Guild):
    channel = guild.system_channel
    if not channel or not channel.permissions_for(guild.me).send_messages:
        channel = next(
            (
                c
                for c in guild.text_channels
                if c.permissions_for(guild.me).send_messages
            ),
            None,
        )
    if channel:
        await channel.send(
            "Спасибо за добавление! Нажми кнопку ниже, чтобы привязать GitHub "
            "(потом всегда можно поменять через `/setup`, а панель с кнопкой кинуть через `/panel`).",
            view=SetupView(),
        )


@tree.command(name="setup", description="Открыть окно настройки GitHub")
@app_commands.guild_only()
async def setup_cmd(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message(
            "Эта команда работает только на сервере.", ephemeral=True
        )
        return
    if not is_admin(interaction):
        await interaction.response.send_message(
            "Только для админов сервера.", ephemeral=True
        )
        return
    await interaction.response.send_modal(SetupModal())


@tree.command(name="monitoring", description="Настроить авто-статистику и оповещения о релизах")
@app_commands.guild_only()
@app_commands.describe(
    stats_channel="Канал для ежедневной статистики",
    release_channel="Канал для новых релизов",
    release_role="Роль, которую пинговать при релизе (@release)",
)
async def monitoring_cmd(
    interaction: discord.Interaction,
    stats_channel: discord.TextChannel | None = None,
    release_channel: discord.TextChannel | None = None,
    release_role: discord.Role | None = None,
):
    if interaction.guild_id is None:
        await interaction.response.send_message(
            "Эта команда работает только на сервере.", ephemeral=True
        )
        return
    if not is_admin(interaction):
        await interaction.response.send_message(
            "Настраивать мониторинг могут только админы.", ephemeral=True
        )
        return

    cfg = get_config(interaction.guild_id)
    if not cfg:
        await interaction.response.send_message(
            "Сначала настрой GitHub через `/setup`.", ephemeral=True
        )
        return

    if stats_channel is not None:
        cfg["stats_channel_id"] = stats_channel.id
    if release_channel is not None:
        cfg["release_channel_id"] = release_channel.id
    if release_role is not None:
        cfg["release_role_id"] = release_role.id

    save_config(interaction.guild_id, cfg)

    stats_info = f"<#{cfg['stats_channel_id']}>" if cfg.get("stats_channel_id") else "не задан"
    rel_info = f"<#{cfg['release_channel_id']}>" if cfg.get("release_channel_id") else "не задан"
    role_info = f"<@&{cfg['release_role_id']}>" if cfg.get("release_role_id") else "без пинга"

    await interaction.response.send_message(
        f"Мониторинг обновлён:\n"
        f"• Канал статистики (раз в 24ч): {stats_info}\n"
        f"• Канал релизов (проверка каждые 5 мин): {rel_info}\n"
        f"• Роль для пинга: {role_info}",
        ephemeral=True,
    )


@tree.command(name="stats", description="Показать текущую статистику репозитория")
@app_commands.guild_only()
async def stats_cmd(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message(
            "Эта команда работает только на сервере.", ephemeral=True
        )
        return
    cfg = get_config(interaction.guild_id)
    if not cfg:
        await interaction.response.send_message(
            "Бот ещё не настроен. Напиши `/setup`.", ephemeral=True
        )
        return

    await interaction.response.defer(thinking=True)
    try:
        data = await fetch_repo_stats(cfg)
        await interaction.followup.send(embed=build_stats_embed(data))
    except Exception as e:
        await interaction.followup.send(f"Ошибка GitHub: ```{str(e)[:500]}```")


@tree.command(name="panel", description="Отправить в этот канал панель с кнопкой для создания Issue")
@app_commands.guild_only()
async def panel_cmd(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message(
            "Эта команда работает только на сервере.", ephemeral=True
        )
        return
    if not is_admin(interaction):
        await interaction.response.send_message(
            "Размещать панель могут только админы.", ephemeral=True
        )
        return

    embed = discord.Embed(
        title="Нашли баг или есть идея?",
        description=(
            "Нажми кнопку ниже, чтобы отправить обращение прямо разработчикам в GitHub.\n\n"
            "1️⃣ Нажми **«Создать обращение (Issue)»**\n"
            "2️⃣ Выбери категорию (баг, идея, вопрос и т.д.)\n"
            "3️⃣ Опиши суть — и готово!"
        ),
        color=discord.Color.blurple(),
    )
    await interaction.channel.send(embed=embed, view=IssuePanelView())
    await interaction.response.send_message("Панель отправлена!", ephemeral=True)


@tree.command(name="status", description="Поменять статус «Играет в ...»")
@app_commands.guild_only()
@app_commands.describe(text="Например: Mecta 1.1 (пусто — убрать статус)")
async def status_cmd(interaction: discord.Interaction, text: str = ""):
    if not interaction.guild:
        await interaction.response.send_message(
            "Эта команда работает только на сервере.", ephemeral=True
        )
        return
    if not is_admin(interaction):
        await interaction.response.send_message(
            "Менять статус могут только админы.", ephemeral=True
        )
        return

    text = text.strip()
    if text:
        await bot.change_presence(activity=discord.Game(name=text))
        save_status(text)
        await interaction.response.send_message(
            f"Статус обновлён: **Играет в {text}**", ephemeral=True
        )
    else:
        await bot.change_presence(activity=None)
        save_status("")
        await interaction.response.send_message("Статус сброшен.", ephemeral=True)


@tree.command(name="issue", description="Создать Issue в GitHub")
@app_commands.guild_only()
@app_commands.describe(title="Заголовок", body="Описание", label="Категория (метка)")
@app_commands.choices(
    label=[
        app_commands.Choice(name="🐛 Баг / поломка", value="bug"),
        app_commands.Choice(name="💡 Идея / улучшение", value="enhancement"),
        app_commands.Choice(name="❓ Вопрос", value="question"),
        app_commands.Choice(name="📄 Документация", value="documentation"),
        app_commands.Choice(name="🆘 Нужна помощь", value="help wanted"),
    ]
)
async def issue(
    interaction: discord.Interaction,
    title: str,
    body: str,
    label: app_commands.Choice[str] | None = None,
):
    if interaction.guild_id is None:
        await interaction.response.send_message(
            "Эта команда работает только на сервере.", ephemeral=True
        )
        return
    cfg = get_config(interaction.guild_id)
    if not cfg:
        await interaction.response.send_message(
            "Бот ещё не настроен. Напиши `/setup`.", ephemeral=True
        )
        return
    if not has_access(interaction, cfg):
        await interaction.response.send_message("Нет прав.", ephemeral=True)
        return

    chosen_label = label.value if label else "bug"
    await create_github_issue(interaction, cfg, title, body, chosen_label)


@tree.command(name="build", description="Запустить сборку в GitHub Actions")
@app_commands.guild_only()
@app_commands.describe(branch="Ветка (по умолчанию main)")
async def build(interaction: discord.Interaction, branch: str = "main"):
    if interaction.guild_id is None:
        await interaction.response.send_message(
            "Эта команда работает только на сервере.", ephemeral=True
        )
        return
    cfg = get_config(interaction.guild_id)
    if not cfg:
        await interaction.response.send_message(
            "Бот ещё не настроен. Напиши `/setup`.", ephemeral=True
        )
        return
    if not has_access(interaction, cfg):
        await interaction.response.send_message("Нет прав.", ephemeral=True)
        return

    await interaction.response.defer(thinking=True)
    url = f"https://api.github.com/repos/{cfg['repo']}/actions/workflows/{cfg['workflow']}/dispatches"

    async with aiohttp.ClientSession() as session:
        async with session.post(
            url, headers=gh_headers(cfg["github_token"]), json={"ref": branch}
        ) as resp:
            if resp.status == 204:
                await interaction.followup.send(
                    f"Сборка `{cfg['workflow']}` запущена на ветке `{branch}`."
                )
            else:
                text = await resp.text()
                await interaction.followup.send(
                    f"Ошибка запуска ({resp.status}): ```{text[:500]}```"
                )


if not DISCORD_TOKEN:
    raise RuntimeError("Не задана переменная окружения DISCORD_TOKEN")

bot.run(DISCORD_TOKEN)
