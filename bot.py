import json
import os
import aiohttp
import discord
from discord import app_commands

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
CONFIG_FILE = "configs.json"
STATUS_FILE = "status.json"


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


# --- Всплывающая форма настройки (Modal) ---
class SetupModal(discord.ui.Modal, title="Настройка GitHub-бота"):
    github_token = discord.ui.TextInput(
        label="GitHub Token (Fine-grained PAT)",
        placeholder="github_pat_...",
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

        save_config(
            interaction.guild_id,
            {
                "github_token": self.github_token.value.strip(),
                "repo": self.repo.value.strip(),
                "workflow": self.workflow.value.strip(),
                "allowed_role_ids": allowed_ids,
            },
        )
        roles_info = ", ".join(f"`{r}`" for r in allowed_ids) if allowed_ids else "все участники"
        await interaction.response.send_message(
            f"Готово! Бот настроен на репозиторий `{self.repo.value.strip()}`.\n"
            f"Доступ: {roles_info}.\n"
            f"Теперь доступны `/issue`, `/build` и `/status`.",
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
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "Настраивать бота может только админ сервера.", ephemeral=True
            )
            return
        await interaction.response.send_modal(SetupModal())


# --- Инициализация ---
intents = discord.Intents.default()
bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)


def has_access(interaction: discord.Interaction, cfg: dict) -> bool:
    allowed_ids = cfg.get("allowed_role_ids", [])
    if not allowed_ids:
        return True
    return any(role.id in allowed_ids for role in interaction.user.roles)


def gh_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


@bot.event
async def on_ready():
    bot.add_view(SetupView())
    await tree.sync()

    saved = load_status()
    if saved:
        await bot.change_presence(activity=discord.Game(name=saved))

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
            "(потом всегда можно поменять через `/setup`).",
            view=SetupView(),
        )


@tree.command(name="setup", description="Открыть окно настройки GitHub")
async def setup_cmd(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "Только для админов сервера.", ephemeral=True
        )
        return
    await interaction.response.send_modal(SetupModal())


@tree.command(name="status", description="Поменять статус «Играет в ...»")
@app_commands.describe(text="Например: Mecta 1.1 (пусто — убрать статус)")
async def status_cmd(interaction: discord.Interaction, text: str = ""):
    if not interaction.user.guild_permissions.administrator:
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
@app_commands.describe(title="Заголовок", body="Описание", label="Тег (bug, enhancement)")
async def issue(
    interaction: discord.Interaction,
    title: str,
    body: str,
    label: str = "bug",
):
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
                await interaction.followup.send(f"Issue создан: {data['html_url']}")
            else:
                text = await resp.text()
                await interaction.followup.send(
                    f"Ошибка GitHub ({resp.status}): ```{text[:500]}```"
                )


@tree.command(name="build", description="Запустить сборку в GitHub Actions")
@app_commands.describe(branch="Ветка (по умолчанию main)")
async def build(interaction: discord.Interaction, branch: str = "main"):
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
