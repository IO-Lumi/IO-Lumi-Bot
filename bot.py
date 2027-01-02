import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
CONFIG_FILE = Path("configs.json")
STATUS_FILE = Path("status.json")
API = "https://api.github.com"
MAX_FILE_SIZE = 100 * 1024 * 1024

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("io-lumi")


def read_json(path: Path, default: Any):
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError):
        log.exception("Cannot read %s", path)
        return default


def write_json(path: Path, data: Any):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def configs():
    value = read_json(CONFIG_FILE, {})
    return value if isinstance(value, dict) else {}


def config_for(guild_id: int):
    return configs().get(str(guild_id))


def save_config(guild_id: int, value: dict):
    all_configs = configs()
    all_configs[str(guild_id)] = value
    write_json(CONFIG_FILE, all_configs)


def headers():
    if not GITHUB_TOKEN:
        raise RuntimeError("GITHUB_TOKEN is missing from the bot host environment.")
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "IO-Lumi-Bot",
    }


async def gh(method: str, path: str, *, payload=None, params=None, data=None, extra_headers=None):
    h = headers()
    if extra_headers:
        h.update(extra_headers)
    url = path if path.startswith("https://") else API + path
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as session:
        async with session.request(method, url, headers=h, json=payload, params=params, data=data) as response:
            raw = await response.text()
            try:
                result = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                result = {"message": raw[:1000]}
            return response.status, result


def error_text(status, result):
    return f"GitHub HTTP {status}: {result.get('message', 'unknown error')}"


def manager(interaction, cfg):
    if isinstance(interaction.user, discord.Member):
        if interaction.user.guild_permissions.administrator:
            return True
        roles = {int(x) for x in cfg.get("manager_role_ids", [])}
        return any(role.id in roles for role in interaction.user.roles)
    return False


def issue_access(interaction, cfg):
    roles = {int(x) for x in cfg.get("issue_role_ids", [])}
    if not roles:
        return True
    return isinstance(interaction.user, discord.Member) and any(
        role.id in roles for role in interaction.user.roles
    )


def clean_name(name):
    value = re.sub(r"[^A-Za-z0-9А-Яа-яЁё._() -]", "_", Path(name).name).strip(" .")
    return value[:180] or "asset.bin"


def release_embed(data):
    tag = data.get("tag_name", "unknown")
    embed = discord.Embed(
        title=f"Обновление: {data.get('name') or tag}",
        url=data.get("html_url"),
        description=(data.get("body") or "Описание релиза не добавлено.")[:3500],
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Версия", value=tag)
    assets = data.get("assets", [])
    if assets:
        embed.add_field(
            name="Файлы",
            value="\n".join(f"[{a['name']}]({a['browser_download_url']})" for a in assets[:10]),
            inline=False,
        )
    embed.set_footer(text="IO Lumi Team")
    return embed


async def announce(cfg, release):
    channel_id = cfg.get("release_channel_id")
    if not channel_id:
        return
    channel = bot.get_channel(int(channel_id)) or await bot.fetch_channel(int(channel_id))
    role_id = cfg.get("release_role_id")
    await channel.send(
        content=f"<@&{role_id}>" if role_id else None,
        embed=release_embed(release),
        allowed_mentions=discord.AllowedMentions(roles=bool(role_id)),
    )


ISSUE_CATEGORIES = {
    "bug": ("Баг", "🐛"),
    "enhancement": ("Предложение", "💡"),
    "question": ("Вопрос", "❓"),
    "documentation": ("Документация", "📄"),
}


async def send_issue(interaction, cfg, title, body, category):
    await interaction.response.defer(ephemeral=True, thinking=True)
    status, result = await gh(
        "POST",
        f"/repos/{cfg['repo']}/issues",
        payload={"title": title[:250], "body": body + f"\n\n---\nСоздано из Discord: {interaction.user}"},
    )
    if status != 201:
        await interaction.followup.send(error_text(status, result), ephemeral=True)
        return
    label, emoji = ISSUE_CATEGORIES.get(category, ("Вопрос", "❓"))
    embed = discord.Embed(
        title="Обращение создано",
        description=f"[{result.get('title', title)}]({result.get('html_url')})",
        color=discord.Color.green(),
    )
    embed.add_field(name="Категория", value=f"{emoji} {label}")
    await interaction.followup.send(embed=embed, ephemeral=True)


class IssueModal(discord.ui.Modal, title="Новое обращение"):
    title_field = discord.ui.TextInput(label="Заголовок", max_length=150)
    body_field = discord.ui.TextInput(
        label="Описание", style=discord.TextStyle.paragraph, max_length=3500
    )

    def __init__(self, category, guild_id):
        super().__init__()
        self.category = category
        self.guild_id = guild_id

    async def on_submit(self, interaction):
        cfg = config_for(self.guild_id)
        if not cfg or not issue_access(interaction, cfg):
            await interaction.response.send_message("Нет доступа или бот не настроен.", ephemeral=True)
            return
        await send_issue(interaction, cfg, self.title_field.value, self.body_field.value, self.category)


class CategorySelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            placeholder="Выбери категорию",
            options=[
                discord.SelectOption(label=label, value=key, emoji=emoji)
                for key, (label, emoji) in ISSUE_CATEGORIES.items()
            ],
        )

    async def callback(self, interaction):
        if interaction.guild_id is None:
            await interaction.response.send_message("Только на сервере.", ephemeral=True)
            return
        await interaction.response.send_modal(IssueModal(self.values[0], interaction.guild_id))


class CategoryView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(CategorySelect())


class IssuePanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Создать обращение", style=discord.ButtonStyle.primary,
                       emoji="📝", custom_id="io_lumi:issue")
    async def issue_button(self, interaction, button):
        cfg = config_for(interaction.guild_id) if interaction.guild_id else None
        if not cfg or not issue_access(interaction, cfg):
            await interaction.response.send_message("Нет доступа или бот не настроен.", ephemeral=True)
            return
        await interaction.response.send_message("Выбери категорию:", view=CategoryView(), ephemeral=True)


class LumiBot(discord.Client):
    async def setup_hook(self):
        self.add_view(IssuePanel())
        await tree.sync()
        if not monitor.is_running():
            monitor.start()


bot = LumiBot(intents=discord.Intents.default())
tree = app_commands.CommandTree(bot)


@tasks.loop(minutes=3)
async def monitor():
    for guild_id, cfg in configs().items():
        repo = cfg.get("repo")
        if not repo or not cfg.get("release_channel_id"):
            continue
        try:
            status, release = await gh("GET", f"/repos/{repo}/releases/latest")
            if status == 404:
                continue
            if status != 200:
                log.warning("%s", error_text(status, release))
                continue
            tag = release.get("tag_name")
            if not tag:
                continue
            old = cfg.get("last_release_tag")
            if old is None:
                cfg["last_release_tag"] = tag
                save_config(int(guild_id), cfg)
            elif tag != old:
                await announce(cfg, release)
                cfg["last_release_tag"] = tag
                save_config(int(guild_id), cfg)
        except Exception:
            log.exception("Release monitor failed for %s", repo)


@monitor.before_loop
async def before_monitor():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    log.info("Logged in as %s", bot.user)
    saved = read_json(STATUS_FILE, {}).get("text", "")
    if saved:
        await bot.change_presence(activity=discord.Game(name=saved))


@tree.command(name="setup", description="Настроить GitHub-репозиторий и канал обновлений")
@app_commands.guild_only()
async def setup_cmd(
    interaction: discord.Interaction,
    repo: str,
    release_channel: discord.TextChannel,
    release_role: discord.Role | None = None,
    manager_roles: str = "",
    issue_roles: str = "",
    workflow: str = "build.yml",
):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("Только для администраторов.", ephemeral=True)
        return
    repo = repo.strip()
    workflow = workflow.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?", workflow):
        await interaction.response.send_message("Имя workflow должно быть файлом, например build.yml.", ephemeral=True)
        return
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        await interaction.response.send_message("Формат репозитория: IO-Lumi/Mecta.", ephemeral=True)
        return
    try:
        managers = [int(x.strip()) for x in manager_roles.split(",") if x.strip()]
        issues = [int(x.strip()) for x in issue_roles.split(",") if x.strip()]
    except ValueError:
        await interaction.response.send_message("ID ролей должны быть числами через запятую.", ephemeral=True)
        return
    status, data = await gh("GET", f"/repos/{repo}")
    if status != 200:
        await interaction.response.send_message(error_text(status, data), ephemeral=True)
        return
    cfg = config_for(interaction.guild_id) or {}
    cfg.update({
        "repo": repo,
        "release_channel_id": release_channel.id,
        "release_role_id": release_role.id if release_role else None,
        "manager_role_ids": managers,
        "issue_role_ids": issues,
        "workflow": workflow or "build.yml",
    })
    save_config(interaction.guild_id, cfg)
    await interaction.response.send_message(
        f"Настроено: {repo}\nКанал обновлений: {release_channel.mention}\nGitHub-токен хранится только в .env на хостинге.",
        ephemeral=True,
    )


@tree.command(name="release", description="Опубликовать GitHub Release с установщиками")
@app_commands.guild_only()
async def release_cmd(
    interaction: discord.Interaction,
    version: str,
    name: str,
    notes: str,
    file1: discord.Attachment,
    file2: discord.Attachment | None = None,
    file3: discord.Attachment | None = None,
    file4: discord.Attachment | None = None,
    file5: discord.Attachment | None = None,
):
    cfg = config_for(interaction.guild_id) if interaction.guild_id else None
    if not cfg or not manager(interaction, cfg):
        await interaction.response.send_message("Бот не настроен или у тебя нет прав на релиз.", ephemeral=True)
        return
    version = version.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}", version):
        await interaction.response.send_message("Некорректный тег версии.", ephemeral=True)
        return
    files = [x for x in (file1, file2, file3, file4, file5) if x]
    names = [clean_name(x.filename) for x in files]
    if not name.strip() or not notes.strip():
        await interaction.response.send_message("Укажи название и описание релиза.", ephemeral=True)
        return
    if any(x.size > MAX_FILE_SIZE for x in files) or len(set(names)) != len(names):
        await interaction.response.send_message("Максимум 5 файлов, до 100 МБ каждый; имена должны отличаться.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    repo = cfg["repo"]
    status, draft = await gh(
        "POST", f"/repos/{repo}/releases",
        payload={"tag_name": version, "name": name[:200], "body": notes[:125000],
                 "draft": True, "prerelease": False},
    )
    if status != 201:
        await interaction.followup.send(error_text(status, draft), ephemeral=True)
        return
    upload_url = draft["upload_url"].split("{", 1)[0]
    uploaded = []
    for attachment, filename in zip(files, names):
        try:
            content = await attachment.read()
            if len(content) > MAX_FILE_SIZE:
                raise ValueError("Размер файла больше 100 МБ.")
            asset_status, asset = await gh(
                "POST", upload_url, params={"name": filename}, data=content,
                extra_headers={"Content-Type": attachment.content_type or "application/octet-stream"},
            )
            if asset_status not in (200, 201):
                raise RuntimeError(error_text(asset_status, asset))
            uploaded.append(filename)
        except Exception as exc:
            log.exception("Asset upload failed")
            await interaction.followup.send(
                f"Черновик создан, но файл {filename} не загрузился: {str(exc)[:500]}\n{draft.get('html_url')}",
                ephemeral=True,
            )
            return
    status, published = await gh(
        "PATCH", f"/repos/{repo}/releases/{draft['id']}", payload={"draft": False}
    )
    if status != 200:
        await interaction.followup.send(
            f"Файлы загружены, но релиз не опубликован: {error_text(status, published)}",
            ephemeral=True,
        )
        return
    cfg["last_release_tag"] = published.get("tag_name", version)
    save_config(interaction.guild_id, cfg)
    try:
        await announce(cfg, published)
    except Exception:
        log.exception("Release published but Discord announcement failed")
    embed = release_embed(published)
    embed.add_field(name="Загружено", value=", ".join(uploaded))
    await interaction.followup.send(embed=embed, ephemeral=True)


@tree.command(name="issue", description="Создать GitHub Issue")
@app_commands.guild_only()
@app_commands.choices(category=[
    app_commands.Choice(name="Баг", value="bug"),
    app_commands.Choice(name="Предложение", value="enhancement"),
    app_commands.Choice(name="Вопрос", value="question"),
    app_commands.Choice(name="Документация", value="documentation"),
])
async def issue_cmd(interaction: discord.Interaction, title: str, body: str,
                    category: app_commands.Choice[str] | None = None):
    cfg = config_for(interaction.guild_id) if interaction.guild_id else None
    if not cfg or not issue_access(interaction, cfg):
        await interaction.response.send_message("Бот не настроен или нет доступа.", ephemeral=True)
        return
    await send_issue(interaction, cfg, title, body, category.value if category else "bug")


@tree.command(name="panel", description="Опубликовать панель багов и предложений")
@app_commands.guild_only()
async def panel_cmd(interaction: discord.Interaction):
    cfg = config_for(interaction.guild_id) if interaction.guild_id else None
    if not cfg or not manager(interaction, cfg):
        await interaction.response.send_message("Бот не настроен или нет прав.", ephemeral=True)
        return
    embed = discord.Embed(
        title="Нашли баг или есть идея?",
        description="Нажми кнопку, выбери категорию и заполни форму. Обращение появится в GitHub Issues.",
        color=discord.Color.blurple(),
    )
    await interaction.channel.send(embed=embed, view=IssuePanel())
    await interaction.response.send_message("Панель опубликована.", ephemeral=True)


@tree.command(name="build", description="Запустить GitHub Actions workflow")
@app_commands.guild_only()
async def build_cmd(interaction: discord.Interaction, branch: str = "main"):
    cfg = config_for(interaction.guild_id) if interaction.guild_id else None
    if not cfg or not manager(interaction, cfg):
        await interaction.response.send_message("Бот не настроен или нет прав.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    workflow = cfg.get("workflow", "build.yml")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?", workflow):
        await interaction.followup.send("В /setup указано некорректное имя workflow.", ephemeral=True)
        return
    branch = branch.strip()
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", branch) or ".." in branch:
        await interaction.followup.send("Некорректное имя ветки.", ephemeral=True)
        return
    status, result = await gh(
        "POST", f"/repos/{cfg['repo']}/actions/workflows/{workflow}/dispatches",
        payload={"ref": branch.strip()},
    )
    if status == 204:
        await interaction.followup.send(f"Сборка {workflow} запущена на ветке {branch}.", ephemeral=True)
    else:
        await interaction.followup.send(
            f"{error_text(status, result)}. Проверь workflow_dispatch в файле сборки.",
            ephemeral=True,
        )


@tree.command(name="stats", description="Показать статистику репозитория")
@app_commands.guild_only()
async def stats_cmd(interaction: discord.Interaction):
    cfg = config_for(interaction.guild_id) if interaction.guild_id else None
    if not cfg:
        await interaction.response.send_message("Сначала выполни /setup.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    status, data = await gh("GET", f"/repos/{cfg['repo']}")
    if status != 200:
        await interaction.followup.send(error_text(status, data), ephemeral=True)
        return
    embed = discord.Embed(title=data.get("full_name", cfg["repo"]),
                          url=data.get("html_url"), color=discord.Color.blurple())
    embed.add_field(name="Звёзды", value=str(data.get("stargazers_count", 0)))
    embed.add_field(name="Форки", value=str(data.get("forks_count", 0)))
    embed.add_field(name="Открытые issues", value=str(data.get("open_issues_count", 0)))
    embed.add_field(name="Последний push", value=(data.get("pushed_at") or "—")[:10], inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)


@tree.command(name="status", description="Поменять игровой статус бота")
@app_commands.guild_only()
async def status_cmd(interaction: discord.Interaction, text: str = ""):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("Только для администраторов.", ephemeral=True)
        return
    value = text.strip()[:128]
    await bot.change_presence(activity=discord.Game(name=value) if value else None)
    write_json(STATUS_FILE, {"text": value})
    await interaction.response.send_message(
        f"Статус обновлён: Играет в {value}" if value else "Статус сброшен.",
        ephemeral=True,
    )


@tree.command(name="help", description="Список команд")
async def help_cmd(interaction: discord.Interaction):
    embed = discord.Embed(title="IO Lumi Bot", description="Инструменты команды IO Lumi.",
                          color=discord.Color.blurple())
    embed.add_field(name="/release", value="Опубликовать релиз с файлами.", inline=False)
    embed.add_field(name="/issue и /panel", value="Отправить баг-репорт или предложение.", inline=False)
    embed.add_field(name="/build", value="Запустить GitHub Actions.", inline=False)
    embed.add_field(name="/stats", value="Статистика репозитория.", inline=False)
    embed.add_field(name="/setup", value="Настройка репозитория и канала.", inline=False)
    embed.add_field(name="/status", value="Игровой статус бота.", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


def remove_legacy_tokens():
    data = read_json(CONFIG_FILE, {})
    changed = False
    if isinstance(data, dict):
        for guild_config in data.values():
            if isinstance(guild_config, dict) and "github_token" in guild_config:
                guild_config.pop("github_token", None)
                changed = True
    if changed:
        write_json(CONFIG_FILE, data)
        log.info("Removed legacy GitHub tokens from configs.json")


@bot.event
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    log.error("Slash command failed: %s", error, exc_info=error)
    message = "Команда не выполнилась. Подробности записаны в журнал бота."
    if isinstance(error, app_commands.MissingPermissions):
        message = "Недостаточно прав для этой команды."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        log.exception("Could not send command error response")


def main():
    remove_legacy_tokens()
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN is missing. Add it to the host environment.")
    if not GITHUB_TOKEN:
        log.warning("GITHUB_TOKEN is missing; GitHub commands will not work.")
    bot.run(DISCORD_TOKEN)


if __name__ == "__main__":
    main()
