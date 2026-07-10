from __future__ import annotations

import asyncio
import io
import logging
import math
import os
import sqlite3
import unicodedata
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv
from PIL import Image, ImageOps, UnidentifiedImageError


load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("DISCORD_GUILD_ID")
CATALOGO_CHANNEL_ID = os.getenv("DISCORD_CATALOGO_CHANNEL_ID")

if not TOKEN:
    raise RuntimeError("Faltou colocar o DISCORD_TOKEN no arquivo .env")

if not GUILD_ID:
    raise RuntimeError("Faltou colocar o DISCORD_GUILD_ID no arquivo .env")

try:
    GUILD = discord.Object(id=int(GUILD_ID))
except ValueError as exc:
    raise RuntimeError("DISCORD_GUILD_ID precisa ser um número inteiro.") from exc

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("DISCORD_DB_PATH", str(BASE_DIR / "filmes.db"))).expanduser().resolve()
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

LOG_PATH = Path(os.getenv("DISCORD_LOG_PATH", str(BASE_DIR / "motocatalogo.log"))).expanduser().resolve()
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

POSTERS_DIR = Path(
    os.getenv("DISCORD_POSTERS_DIR", str(BASE_DIR / "posters"))
).expanduser().resolve()
POSTERS_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("motocatalogo")

MAX_COMENTARIO_PALAVRAS = 2
MAX_COMENTARIO_CARACTERES = 24
MAX_TITULO_CARACTERES = 200
MAX_FILMES_POR_CATEGORIA = 5
MAX_LINHAS_NOTAS_EMBED = 40
MAX_ITENS_LISTAGEM = 40
MAX_IMAGEM_ENTRADA_BYTES = 8 * 1024 * 1024
POSTER_LARGURA = 480
POSTER_ALTURA = 720
ANO_MINIMO_FILME = 1888
ANO_MAXIMO_ADICIONAL = 5
DATA_INDICACAO_MINIMA = date(1900, 1, 1)
MIN_INDICACOES_RANKING_CINEASTAS = 4
MIN_AVALIACOES_RANKING_CRITICOS = 4

Image.MAX_IMAGE_PIXELS = 25_000_000

FUSO_LOCAL = ZoneInfo("America/Sao_Paulo")

MENSAGEM_ERRO_GENERICO = (
    "A Sabrina Carpenter tentou salvar a operação no refrão, mas o bot errou a coreografia. "
    "Tente novamente; o erro técnico ficou registrado."
)

ALLOWED_MENTIONS_NONE = discord.AllowedMentions.none()

CATEGORIAS = (
    "𝐌𝐀𝐆𝐈𝐀 & 𝐂𝐈𝐍𝐄𝐌𝐀",
    "𝐏𝐀𝐔𝐋𝐄𝐑𝐀",
    "𝐀𝐋𝐓𝐀𝐌𝐄𝐍𝐓𝐄 𝐌𝐀𝐈𝐒 𝐎𝐔 𝐌𝐄𝐍𝐎𝐒",
    "𝐁𝐔𝐗𝐀",
    "𝐒𝐀𝐋𝐀𝐌𝐈𝐍𝐇𝐎",
)

PLATAFORMAS_STREAMING = (
    ("disney", "Disney+"),
    ("netflix", "Netflix"),
    ("globoplay", "Globoplay"),
    ("hbo_max", "HBO Max"),
    ("prime_video", "Prime Video"),
    ("apple_tv_plus", "Apple TV+"),
    ("paramount_plus", "Paramount+"),
    ("crunchyroll", "Crunchyroll"),
)


# ---------- Utilidades gerais ----------


def agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def conectar() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def coluna_existe(conn: sqlite3.Connection, tabela: str, coluna: str) -> bool:
    colunas = conn.execute(f"PRAGMA table_info({tabela})").fetchall()
    return coluna in {item["name"] for item in colunas}


def normalizar_titulo(titulo: str) -> str:
    texto = unicodedata.normalize("NFKC", titulo or "")
    return " ".join(texto.strip().casefold().split())


def preparar_banco() -> None:
    with conectar() as conn:
        conn.executescript("""
        PRAGMA journal_mode = WAL;

        CREATE TABLE IF NOT EXISTS users (
            discord_id TEXT PRIMARY KEY,
            nome TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS movies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            titulo TEXT NOT NULL,
            titulo_normalizado TEXT,
            ano INTEGER,
            escolhido_por TEXT NOT NULL,
            cadastrado_por TEXT,
            criado_em TEXT NOT NULL,
            data_indicacao TEXT,
            plataformas TEXT,
            imagem_url TEXT,
            poster_path TEXT,
            catalog_channel_id TEXT,
            catalog_message_id TEXT
        );

        CREATE TABLE IF NOT EXISTS ratings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            movie_id INTEGER NOT NULL,
            user_id TEXT NOT NULL,
            nota REAL NOT NULL,
            comentario TEXT,
            criado_em TEXT NOT NULL,
            UNIQUE(movie_id, user_id),
            FOREIGN KEY(movie_id) REFERENCES movies(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS rating_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            movie_id INTEGER NOT NULL,
            user_id TEXT NOT NULL,
            nota REAL,
            comentario TEXT,
            acao TEXT NOT NULL,
            registrado_em TEXT NOT NULL,
            FOREIGN KEY(movie_id) REFERENCES movies(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS user_movie_preferences (
            guild_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            favorite_movie_id INTEGER,
            hated_movie_id INTEGER,
            PRIMARY KEY(guild_id, user_id),
            FOREIGN KEY(favorite_movie_id) REFERENCES movies(id) ON DELETE SET NULL,
            FOREIGN KEY(hated_movie_id) REFERENCES movies(id) ON DELETE SET NULL
        );
        """)

        # Migra bancos criados por versões anteriores sem apagar dados.
        migracoes_movies = {
            "imagem_url": "TEXT",
            "data_indicacao": "TEXT",
            "plataformas": "TEXT",
            "titulo_normalizado": "TEXT",
            "cadastrado_por": "TEXT",
            "poster_path": "TEXT",
            "catalog_channel_id": "TEXT",
            "catalog_message_id": "TEXT",
        }
        for coluna, tipo in migracoes_movies.items():
            if not coluna_existe(conn, "movies", coluna):
                conn.execute(f"ALTER TABLE movies ADD COLUMN {coluna} {tipo}")

        registros = conn.execute(
            "SELECT id, titulo, escolhido_por, titulo_normalizado, cadastrado_por FROM movies"
        ).fetchall()
        for registro in registros:
            titulo_normalizado = registro["titulo_normalizado"] or normalizar_titulo(registro["titulo"])
            cadastrado_por = registro["cadastrado_por"] or registro["escolhido_por"]
            conn.execute(
                """
                UPDATE movies
                SET titulo_normalizado = ?, cadastrado_por = ?
                WHERE id = ?
                """,
                (titulo_normalizado, cadastrado_por, registro["id"]),
            )

        conn.executescript("""
        CREATE INDEX IF NOT EXISTS idx_movies_guild_titulo_normalizado
            ON movies(guild_id, titulo_normalizado);

        CREATE INDEX IF NOT EXISTS idx_movies_guild_data_indicacao
            ON movies(guild_id, data_indicacao);

        CREATE INDEX IF NOT EXISTS idx_ratings_criado_em
            ON ratings(criado_em);

        CREATE INDEX IF NOT EXISTS idx_rating_history_movie_user_data
            ON rating_history(movie_id, user_id, registrado_em DESC);

        DROP INDEX IF EXISTS idx_movies_guild_id;
        DROP INDEX IF EXISTS idx_ratings_movie_id;
        """)

        duplicatas = conn.execute("""
            SELECT guild_id, titulo_normalizado, ano, COUNT(*) AS total
            FROM movies
            WHERE ano IS NOT NULL
            GROUP BY guild_id, titulo_normalizado, ano
            HAVING COUNT(*) > 1
            LIMIT 1
        """).fetchone()

        if duplicatas:
            logger.warning(
                "Não foi possível criar o índice único de filmes porque já existem duplicatas. "
                "O bloqueio por aplicação continuará ativo."
            )
        else:
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_movies_guild_titulo_ano
                ON movies(guild_id, titulo_normalizado, ano)
                WHERE ano IS NOT NULL
            """)

        # Cria uma entrada inicial de histórico para notas de versões anteriores.
        conn.execute("""
            INSERT INTO rating_history (
                movie_id, user_id, nota, comentario, acao, registrado_em
            )
            SELECT
                r.movie_id,
                r.user_id,
                r.nota,
                r.comentario,
                'importada',
                r.criado_em
            FROM ratings r
            WHERE NOT EXISTS (
                SELECT 1
                FROM rating_history h
                WHERE h.movie_id = r.movie_id
                  AND h.user_id = r.user_id
            )
        """)


def salvar_usuario(user: discord.abc.User) -> None:
    with conectar() as conn:
        conn.execute("""
            INSERT INTO users (discord_id, nome)
            VALUES (?, ?)
            ON CONFLICT(discord_id)
            DO UPDATE SET nome = excluded.nome
        """, (str(user.id), user.display_name))


def escapar(texto: Any) -> str:
    return discord.utils.escape_markdown(str(texto or ""))


def categoria_por_media(media: float) -> str:
    if media >= 8.6:
        return "𝐌𝐀𝐆𝐈𝐀 & 𝐂𝐈𝐍𝐄𝐌𝐀"
    if media >= 7:
        return "𝐏𝐀𝐔𝐋𝐄𝐑𝐀"
    if media >= 4:
        return "𝐀𝐋𝐓𝐀𝐌𝐄𝐍𝐓𝐄 𝐌𝐀𝐈𝐒 𝐎𝐔 𝐌𝐄𝐍𝐎𝐒"
    if media >= 1:
        return "𝐁𝐔𝐗𝐀"
    return "𝐒𝐀𝐋𝐀𝐌𝐈𝐍𝐇𝐎"


def formatar_numero_avaliacao(nota: float) -> str:
    return f"{float(nota):.2f}".rstrip("0").rstrip(".")


def icone_avaliacao(nota: float) -> str:
    return "☆" if float(nota) <= 1 else "★"


def avaliacao_formatada(nota: float) -> str:
    return f"{icone_avaliacao(nota)} {formatar_numero_avaliacao(nota)}"


def media_para_estrelas(media: float) -> str:
    media = max(0.0, min(10.0, float(media)))
    estrelas_5 = round((media / 2) * 2) / 2
    cheias = int(estrelas_5)
    meia = estrelas_5 - cheias == 0.5
    vazias = 5 - cheias - (1 if meia else 0)
    return "★" * cheias + ("½" if meia else "") + "☆" * vazias


def serializar_plataformas(selecionadas: Any) -> str | None:
    chaves_selecionadas = {str(chave) for chave in selecionadas}
    nomes = [
        nome
        for chave, nome in PLATAFORMAS_STREAMING
        if chave in chaves_selecionadas
    ]
    return "|".join(nomes) if nomes else None


def desserializar_plataformas(valor: str | None) -> list[str]:
    if not valor:
        return []

    # Aceita também vírgulas para facilitar uma eventual edição manual no banco.
    partes = {
        item.strip().casefold()
        for item in valor.replace(",", "|").split("|")
        if item.strip()
    }
    return [
        nome
        for _, nome in PLATAFORMAS_STREAMING
        if nome.casefold() in partes
    ]


def chaves_plataformas(valor: str | None) -> list[str]:
    nomes_atuais = set(desserializar_plataformas(valor))
    return [
        chave
        for chave, nome in PLATAFORMAS_STREAMING
        if nome in nomes_atuais
    ]


def formatar_plataformas(valor: str | None) -> str:
    return " · ".join(desserializar_plataformas(valor))


def linha_plataformas(valor: str | None) -> str:
    plataformas = formatar_plataformas(valor)
    return f"\n**Disponível em:** {plataformas}" if plataformas else ""


class SeletorPlataformas(discord.ui.Select):
    def __init__(self, selecionadas: list[str] | None = None):
        selecionadas_set = set(selecionadas or [])
        opcoes = [
            discord.SelectOption(
                label=nome,
                value=chave,
                default=chave in selecionadas_set,
            )
            for chave, nome in PLATAFORMAS_STREAMING
        ]
        super().__init__(
            placeholder="Selecione uma ou mais plataformas",
            min_values=0,
            max_values=len(opcoes),
            options=opcoes,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if isinstance(view, SelecaoPlataformasView):
            view.selecionadas = list(self.values)
        await interaction.response.defer()


class SelecaoPlataformasView(discord.ui.View):
    def __init__(
        self,
        autor_id: int,
        selecionadas: list[str] | None,
        ao_confirmar: Any,
    ):
        super().__init__(timeout=300)
        self.autor_id = autor_id
        self.selecionadas = list(selecionadas or [])
        self.ao_confirmar = ao_confirmar
        self.processando = False
        self.mensagem: Any = None
        self.add_item(SeletorPlataformas(self.selecionadas))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.autor_id:
            return True
        await interaction.response.send_message(
            "Somente quem executou o comando pode usar este seletor.",
            ephemeral=True,
        )
        return False

    async def executar(self, interaction: discord.Interaction, selecionadas: list[str]):
        if self.processando:
            await interaction.response.send_message(
                "Essa operação já está sendo processada.",
                ephemeral=True,
            )
            return

        self.processando = True
        for item in self.children:
            item.disabled = True

        await interaction.response.defer(thinking=True)
        try:
            await self.ao_confirmar(interaction, selecionadas)
        except Exception:
            logger.exception("Falha ao concluir a seleção de plataformas.")
            await interaction.edit_original_response(
                content=MENSAGEM_ERRO_GENERICO,
                embed=None,
                view=None,
                allowed_mentions=ALLOWED_MENTIONS_NONE,
            )
        finally:
            self.stop()

    @discord.ui.button(label="Salvar", style=discord.ButtonStyle.success, row=1)
    async def salvar(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        await self.executar(interaction, list(self.selecionadas))

    @discord.ui.button(
        label="Salvar sem plataforma",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def salvar_sem_plataforma(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        await self.executar(interaction, [])

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.danger, row=1)
    async def cancelar(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        self.stop()
        await interaction.response.edit_message(
            content="Operação cancelada.",
            view=None,
            allowed_mentions=ALLOWED_MENTIONS_NONE,
        )

    async def on_timeout(self):
        if self.mensagem is None:
            return
        for item in self.children:
            item.disabled = True
        try:
            await self.mensagem.edit(
                content="A seleção de plataformas expirou. Execute o comando novamente.",
                view=self,
                allowed_mentions=ALLOWED_MENTIONS_NONE,
            )
        except discord.HTTPException:
            pass


def titulo_com_ano(filme: Any, *, seguro: bool = True) -> str:
    titulo = filme["titulo"]
    if seguro:
        titulo = escapar(titulo)
    if filme["ano"]:
        return f"{titulo} ({filme['ano']})"
    return f"{titulo} (ano pendente)"


def ano_txt(ano: int | None) -> str:
    return f" ({ano})" if ano else ""


def validar_titulo(titulo: str) -> tuple[str | None, str | None]:
    titulo_limpo = " ".join((titulo or "").strip().split())
    if not titulo_limpo:
        return None, "O título não pode ficar vazio."
    if len(titulo_limpo) > MAX_TITULO_CARACTERES:
        return None, (
            f"O título pode ter no máximo {MAX_TITULO_CARACTERES} caracteres. "
            "É espaço suficiente até para diretor que não soube encerrar o próprio filme."
        )
    return titulo_limpo, None


def validar_ano(ano: int) -> str | None:
    ano_maximo = datetime.now(FUSO_LOCAL).year + ANO_MAXIMO_ADICIONAL
    if ano < ANO_MINIMO_FILME or ano > ano_maximo:
        return f"O ano precisa estar entre {ANO_MINIMO_FILME} e {ano_maximo}."
    return None


def data_br_para_iso(data_texto: str) -> tuple[str | None, str | None]:
    try:
        data_obj = datetime.strptime(data_texto.strip(), "%d/%m/%Y").date()
    except (AttributeError, ValueError):
        return None, "Data inválida. Use `DD/MM/AAAA`, por exemplo: `17/06/2026`."

    hoje = datetime.now(FUSO_LOCAL).date()
    if data_obj < DATA_INDICACAO_MINIMA or data_obj > hoje:
        return None, (
            f"A data da indicação precisa estar entre "
            f"{DATA_INDICACAO_MINIMA.strftime('%d/%m/%Y')} e {hoje.strftime('%d/%m/%Y')}."
        )
    return data_obj.isoformat(), None


def data_iso_para_br(data_iso: str | None) -> str:
    if not data_iso:
        return "data não informada"
    try:
        return datetime.strptime(data_iso, "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        return data_iso


def inicio_fim_mes_atual() -> tuple[str, str, str]:
    hoje = datetime.now(FUSO_LOCAL).date()
    inicio = hoje.replace(day=1)
    if hoje.month == 12:
        fim = hoje.replace(year=hoje.year + 1, month=1, day=1)
    else:
        fim = hoje.replace(month=hoje.month + 1, day=1)
    return inicio.isoformat(), fim.isoformat(), inicio.strftime("%m/%Y")


def inicio_fim_mes_atual_utc() -> tuple[str, str, str]:
    inicio_iso, fim_iso, rotulo = inicio_fim_mes_atual()
    inicio = datetime.combine(date.fromisoformat(inicio_iso), time.min, tzinfo=FUSO_LOCAL)
    fim = datetime.combine(date.fromisoformat(fim_iso), time.min, tzinfo=FUSO_LOCAL)
    return (
        inicio.astimezone(timezone.utc).isoformat(timespec="seconds"),
        fim.astimezone(timezone.utc).isoformat(timespec="seconds"),
        rotulo,
    )


def validar_comentario(comentario: str) -> tuple[str | None, str | None]:
    comentario = (comentario or "").strip()
    if not comentario:
        return "", None
    palavras = comentario.split()
    if len(palavras) > MAX_COMENTARIO_PALAVRAS:
        return None, f"O comentário pode ter no máximo {MAX_COMENTARIO_PALAVRAS} palavras."
    if len(comentario) > MAX_COMENTARIO_CARACTERES:
        return None, f"O comentário pode ter no máximo {MAX_COMENTARIO_CARACTERES} caracteres."
    return comentario, None


def eh_admin(interaction: discord.Interaction) -> bool:
    return isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator


async def responder(
    interaction: discord.Interaction,
    mensagem: str | None = None,
    *,
    embed: discord.Embed | None = None,
    file: discord.File | None = None,
    ephemeral: bool = False,
) -> None:
    kwargs: dict[str, Any] = {
        "ephemeral": ephemeral,
        "allowed_mentions": ALLOWED_MENTIONS_NONE,
    }
    if mensagem is not None:
        kwargs["content"] = mensagem
    if embed is not None:
        kwargs["embed"] = embed
    if file is not None:
        kwargs["file"] = file

    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)


async def responder_erro(interaction: discord.Interaction, mensagem: str) -> None:
    await responder(interaction, mensagem, ephemeral=True)


def _converter_poster_png(conteudo: bytes) -> bytes:
    try:
        with Image.open(io.BytesIO(conteudo)) as imagem:
            imagem.seek(0)
            imagem = ImageOps.exif_transpose(imagem)
            imagem = imagem.convert("RGBA")
            fundo = Image.new("RGBA", imagem.size, (255, 255, 255, 255))
            fundo.alpha_composite(imagem)
            imagem_rgb = fundo.convert("RGB")
            poster = ImageOps.fit(
                imagem_rgb,
                (POSTER_LARGURA, POSTER_ALTURA),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            saida = io.BytesIO()
            poster.save(saida, format="PNG", optimize=True, compress_level=9)
            return saida.getvalue()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError("O arquivo enviado não é uma imagem válida.") from exc


async def processar_poster(attachment: discord.Attachment | None) -> tuple[bytes | None, str | None]:
    if attachment is None:
        return None, None

    if attachment.size > MAX_IMAGEM_ENTRADA_BYTES:
        return None, "A imagem pode ter no máximo 8 MB."

    if attachment.content_type and not attachment.content_type.startswith("image/"):
        return None, "O arquivo precisa ser uma imagem. O bot não aceita um PDF fantasiado de pôster."

    try:
        conteudo = await attachment.read()
        poster = await asyncio.to_thread(_converter_poster_png, conteudo)
    except ValueError as exc:
        return None, str(exc)
    except discord.HTTPException:
        return None, "Não consegui baixar a imagem enviada. Tente anexá-la novamente."

    return poster, None


def arquivo_poster(poster_png: bytes) -> discord.File:
    return discord.File(io.BytesIO(poster_png), filename="poster.png")

def escolher_variacao_estavel(opcoes, chave):
    """
    Escolhe uma variação de texto de forma estável.
    Assim o título não muda toda vez que o comando é usado,
    mas pode mudar quando as estatísticas da pessoa mudarem.
    """
    if not opcoes:
        return ""

    chave_texto = str(chave)
    indice = sum((i + 1) * ord(char) for i, char in enumerate(chave_texto)) % len(opcoes)
    return opcoes[indice]


def titulo_perfil_cinefilo(
    nome,
    total_avaliacoes,
    media,
    user_id,
    total_indicados=0,
    media_indicados=None,
    notas_altas=0,
    notas_baixas=0,
    notas_muito_altas=0,
    notas_muito_baixas=0
):
    """
    Cria um título para o perfil cinéfilo com base no comportamento da pessoa.

    Critérios considerados:
    - quantidade de avaliações feitas;
    - média das avaliações dadas;
    - frequência de notas altas;
    - frequência de notas baixas;
    - quantidade de filmes indicados;
    - média dos filmes indicados.
    """
    nome = nome or "Cinéfilo"
    total_avaliacoes = int(total_avaliacoes or 0)
    total_indicados = int(total_indicados or 0)
    notas_altas = int(notas_altas or 0)
    notas_baixas = int(notas_baixas or 0)
    notas_muito_altas = int(notas_muito_altas or 0)
    notas_muito_baixas = int(notas_muito_baixas or 0)

    chave_base = (
        f"{user_id}:av{total_avaliacoes}:ind{total_indicados}:"
        f"altas{notas_altas}:baixas{notas_baixas}:"
        f"maltas{notas_muito_altas}:mbaixas{notas_muito_baixas}"
    )

    if total_avaliacoes <= 0 or media is None:
        if total_indicados >= 6:
            opcoes = [
                "Produtor Executivo Sem Coragem de Votar",
                "Comissário Gordon dos Pôsteres",
                "Curador Fantasma de Gotham",
                "Programador da Sessão sem Impressão Digital",
                "Sabrina Carpenter da Indicação Silenciosa",
                "Barbie sem Monólogo de Defesa",
            ]
        elif total_indicados >= 1:
            opcoes = [
                "Indicação sem Depoimento",
                "Enigma do Catálogo",
                "Figurante Fugido do Pós-Créditos",
                "Observador que Ainda Não Assinou a Ata",
                "Pessoa que Joga o Filme e Sai Correndo",
                "NPC da Curadoria",
            ]
        else:
            opcoes = [
                "Poltrona Vazia com Potencial",
                "Visitante em Modo Incógnito",
                "Cinéfilo Ainda em Carregamento",
                "Alma Penada sem Nota",
                "Vulto no Fundo da Sala",
                "Conta Criada para Ver o Circo Pegar Fogo",
            ]

        titulo = escolher_variacao_estavel(opcoes, f"{chave_base}:sem-avaliacoes")
        return f"{nome}, {titulo}"

    media = float(media)
    media_indicados_num = float(media_indicados) if media_indicados is not None else None

    proporcao_altas = notas_altas / total_avaliacoes
    proporcao_baixas = notas_baixas / total_avaliacoes
    proporcao_muito_altas = notas_muito_altas / total_avaliacoes
    proporcao_muito_baixas = notas_muito_baixas / total_avaliacoes

    if total_avaliacoes < 3:
        if media >= 8:
            opcoes = [
                "Estreante do Tapete Rosa da Barbie",
                "Calouro do Aplauso Fácil",
                "Primeiro Ato Otimista Demais",
                "Promessa do Gostei sem Vergonha",
                "Sabrina Carpenter da Nota de Boas-Vindas",
            ]
        elif media >= 5:
            opcoes = [
                "Estreante do Meio-Termo",
                "Calouro das Ressalvas",
                "Primeiro Ato Cauteloso",
                "Aprendiz da Zona Cinzenta",
                "Figurante do Seis",
            ]
        else:
            opcoes = [
                "Estreante com Prancheta e Má Vontade",
                "Calouro do Julgamento Sumário",
                "Primeiro Ato Sombrio",
                "Promessa da Implicância",
                "Mini-Batman da Reprovação",
            ]

    elif total_indicados >= 8 and media_indicados_num is not None and media_indicados_num >= 8:
        opcoes = [
            "Comissário Gordon da Curadoria",
            "Sabrina Carpenter da Programação Boa",
            "Barbie da Sessão Bem Escolhida",
            "Fornecedor Oficial de Pérolas",
            "Batman do Bom Gosto",
            "Garimpeiro de Ouro do Catálogo",
            "Diretor de Aquisições Premium",
            "A Pessoa que Trouxe Luz para esse Buraco",
        ]
    elif total_indicados >= 8 and media_indicados_num is not None and media_indicados_num <= 4:
        opcoes = [
            "Jigsaw da Curadoria",
            "Açougueiro da Lista",
            "Traficante de Buxa em 4K",
            "Vilão de Origem do Catálogo",
            "Programador da Sessão Punitiva",
            "Fornecedor Oficial de Arrependimento",
            "Criminoso do Algoritmo Caseiro",
            "Pessoa que Transformou o Sofá em Tribunal",
        ]
    elif total_indicados >= 8:
        opcoes = [
            "Motor Barulhento do Catálogo",
            "Agitador Oficial da Sessão",
            "Produtor Executivo da Bagunça",
            "Curador de Volume Alto",
            "Abastecedor Oficial da Lista",
            "Síndico da Programação",
            "Pessoa que Não Deixa o Catálogo Respirar",
            "Empresário do Caos Audiovisual",
        ]

    elif total_avaliacoes >= 15:
        if media >= 7.2:
            opcoes = [
                "Alfred Otimista da Planilha",
                "Arquivo Vivo do Aplauso",
                "Decano da Boa Vontade",
                "Historiador das Estrelas Cheias",
                "Sabrina Carpenter Veterana do Gostei",
                "Curador que Já Viu Muito e Ainda Tem Fé",
            ]
        elif media <= 4.8:
            opcoes = [
                "Alfred da Planilha de Crimes",
                "Arquivo Vivo de Gotham",
                "Decano da Reprovação",
                "Historiador das Notas Baixas",
                "Testemunha de Crimes Audiovisuais",
                "Curador que Já Viu Demais",
            ]
        else:
            opcoes = [
                "Alfred da Planilha",
                "Ancião do Sofá",
                "Decano das Avaliações",
                "Historiador das Notas",
                "Pessoa com Trauma de Tanto Assistir",
                "Veterano da Zona Cinzenta",
            ]

    elif proporcao_altas >= 0.3 and proporcao_baixas >= 0.3:
        opcoes = [
            "Two-Face do Catálogo",
            "Batman e Coringa no Mesmo CPF",
            "Montanha-Russa da Crítica",
            "Bússola Quebrada da Sessão",
            "Coração Partido entre Gênio e Buxa",
            "Especialista em Extremos",
            "Meteorologista do Cinema Instável",
            "Barbie Caos com Prancheta",
        ]

    elif media >= 8.5 or proporcao_muito_altas >= 0.45:
        opcoes = [
            "Barbie da Nota Alta",
            "Sabrina Carpenter do Aplauso Fácil",
            "Apóstolo da Estrela Cheia",
            "Patrono do Gostei",
            "Benzedeiro de Pôster Ruim",
            "Robin Hood das Estrelas",
            "Promotor Público do Final Feliz",
            "Pessoa que Daria 9 para Tela de Carregamento",
        ]
    elif media >= 7.2 or proporcao_altas >= 0.55:
        opcoes = [
            "Entusiasta com Algum Juízo",
            "Advogado dos Filmes Decentes",
            "Defensor Público do Pipocão",
            "Otimista que Ainda Sabe Ler Legenda",
            "Jurado Favorável mas Não Completamente Bobo",
            "Aliado Histórico do Entretenimento",
            "Batman do Sim, Mas Depende",
            "Barbie da Boa Vontade Fiscalizada",
        ]

    elif media <= 3 or proporcao_muito_baixas >= 0.35:
        opcoes = [
            "Batman da Má Vontade",
            "Carrasco de Gotham",
            "Açougueiro da Pipoca",
            "Serra Elétrica da Avaliação",
            "Promotor do Apocalipse Audiovisual",
            "Ceifador de Estrelas",
            "Demolidor de Pôsteres",
            "Inimigo Público do Final Feliz",
            "Pessoa que Veio Estragar o Clima",
        ]
    elif media <= 4.8 or proporcao_baixas >= 0.5:
        opcoes = [
            "Fiscal da Decência Audiovisual",
            "Inspetor de Defeitos",
            "Auditor das Decepções",
            "Sentença Ambulante do Catálogo",
            "Caçador de Promessas Quebradas",
            "Perito em Frustração Cinematográfica",
            "Batman com Dor de Cabeça",
            "Terror Psicológico da Nota Baixa",
        ]

    elif 5 <= media < 6.5:
        opcoes = [
            "Diplomata do Seis",
            "Síndico do Tanto Faz",
            "Funcionário Público da Nota Média",
            "Mestre do 6 com Ressalvas",
            "Fiscal do Meio de Campo",
            "Habitante da Zona Cinzenta",
            "Analista do Quase Nada",
            "Sabrina do Depende",
            "Barbie em Crise de Identidade",
            "Pessoa que Acha Tudo Assistível e Nada Sagrado",
        ]
    elif 6.5 <= media < 7.2:
        opcoes = [
            "Guardião da Nota Justa",
            "Árbitro do Quase Bom",
            "Crítico com Freio de Mão",
            "Equilibrista do Catálogo",
            "Diplomata do Entretenimento",
            "Pessoa que Ainda Não Perdeu a Fé",
            "Batman do Meio Sorriso",
            "Barbie da Aprovação Cautelosa",
        ]

    else:
        opcoes = [
            "Jurado em Consolidação",
            "Cinéfilo de Prancheta Flexível",
            "Avaliador em Desenvolvimento",
            "Voz Emergente do Catálogo",
            "Pessoa de Opinião Perigosamente Instável",
            "Figurante Promovido a Crítico",
            "Recruta da Sessão das Oito",
            "Barbie Ainda sem Profissão Definida",
        ]

    titulo = escolher_variacao_estavel(
        opcoes,
        f"{chave_base}:media{int(media * 100)}:mediaind{int((media_indicados_num or 0) * 100)}"
    )
    return f"{nome}, {titulo}"


def comentario_perfil_cinefilo(
    media,
    total_avaliacoes=0,
    total_indicados=0,
    media_indicados=None,
    notas_altas=0,
    notas_baixas=0
):
    total_avaliacoes = int(total_avaliacoes or 0)
    total_indicados = int(total_indicados or 0)
    notas_altas = int(notas_altas or 0)
    notas_baixas = int(notas_baixas or 0)
    media_indicados_num = float(media_indicados) if media_indicados is not None else None

    if media is None:
        if total_indicados:
            return "Indica filme e foge da própria opinião. Atitude covarde, porém eficiente para gerar caos."
        return "Ainda não avaliou nada. No momento é só uma cadeira ocupando espaço no catálogo."

    media = float(media)
    proporcao_altas = notas_altas / total_avaliacoes if total_avaliacoes else 0
    proporcao_baixas = notas_baixas / total_avaliacoes if total_avaliacoes else 0

    if total_indicados >= 8 and media_indicados_num is not None and media_indicados_num <= 4:
        return "Recomenda com a delicadeza de uma armadilha de terror. O grupo assiste e depois procura advogado."
    if total_indicados >= 8 and media_indicados_num is not None and media_indicados_num >= 8:
        return "A curadoria veio forte. Até Gotham acenderia o Bat-sinal para pedir a próxima indicação."
    if proporcao_altas >= 0.35 and proporcao_baixas >= 0.35:
        return "Perfil imprevisível. Num dia é Barbie sorrindo, no outro é Batman interrogando o filme no porão."
    if media >= 8.5:
        return "Dá nota alta como se todo filme tivesse coreografia da Sabrina Carpenter e orçamento emocional da Barbie. Perigoso, mas agradável."
    if media >= 7:
        return "Costuma gostar sem passar atestado de trouxa. Ainda cabe no Bat-sinal."
    if media >= 5:
        return "Mora no seis com aluguel atrasado. Reclama, suspira, ameaça abandonar e depois assiste a continuação."
    if media >= 3:
        return "Entra na sessão procurando defeito como Batman procurando trauma. Quase sempre acha."
    return "Veio para destruir cartaz, alma e esperança. A sessão termina parecendo cena deletada de filme gore."


def comentario_mais_critico(media):
    media = float(media)
    if media <= 2:
        return "Assistiu com a serra elétrica ligada. Se o filme respirou, perdeu ponto."
    if media <= 4:
        return "Não avalia filmes. Executa réus audiovisuais em praça pública."
    if media <= 6:
        return "Crítico de sobrancelha armada. Nem explosão, sangue falso ou Sabrina Carpenter no pós-créditos garantem perdão."
    return "Foi o mais crítico, o que diz mais sobre a generosidade criminosa do grupo do que sobre essa pessoa."


def comentario_menos_critico(media):
    media = float(media)
    if media >= 9:
        return "Dá estrela como quem joga glitter em Barbie. Bonito, suspeito e estatisticamente perigoso."
    if media >= 7.5:
        return "Generosidade detectada. O catálogo agradece, a planilha desconfia e Gotham abre investigação."
    if media >= 6:
        return "Menos crítico por falta de concorrência. Ainda tem algum rigor, mas não vamos exagerar no elogio."
    return "Mesmo o menos crítico saiu ferido. Período com cheiro de crime audiovisual."




def comentario_sorteio_assistir() -> str:
    opcoes = [
        "Ainda não há testemunhas, notas ou defesa. A sessão será o julgamento inaugural.",
        "Filme sem avaliação detectado. A Sabrina Carpenter não garantiu a qualidade, apenas a escolha.",
        "Ninguém avaliou ainda. Pode ser descoberta histórica ou processo coletivo em formação.",
        "A planilha não sabe de nada. Vocês vão entrar primeiro na cena do crime.",
    ]
    chave = datetime.now(FUSO_LOCAL).strftime("%Y-%m-%d-%H")
    return escolher_variacao_estavel(opcoes, chave)


# ---------- Consultas ----------


def buscar_filme_por_id(
    conn: sqlite3.Connection,
    guild_id: int | str,
    valor: str | int,
) -> tuple[sqlite3.Row | None, str | None]:
    try:
        filme_id = int(valor)
    except (TypeError, ValueError):
        return None, "Escolha o filme na lista sugerida pelo comando."

    filme = conn.execute("""
        SELECT
            id,
            guild_id,
            titulo,
            titulo_normalizado,
            ano,
            escolhido_por,
            cadastrado_por,
            criado_em,
            data_indicacao,
            plataformas,
            imagem_url,
            poster_path,
            catalog_channel_id,
            catalog_message_id
        FROM movies
        WHERE id = ? AND guild_id = ?
    """, (filme_id, str(guild_id))).fetchone()

    if not filme:
        return None, "Não encontrei esse filme neste servidor. Talvez ele tenha sido apagado."
    return filme, None


def buscar_filme_duplicado(
    conn: sqlite3.Connection,
    guild_id: int | str,
    titulo: str,
    ano: int,
    ignorar_id: int | None = None,
) -> sqlite3.Row | None:
    parametros: list[Any] = [str(guild_id), normalizar_titulo(titulo), ano]
    sql = """
        SELECT id, titulo, ano
        FROM movies
        WHERE guild_id = ?
          AND titulo_normalizado = ?
          AND ano = ?
    """
    if ignorar_id is not None:
        sql += " AND id != ?"
        parametros.append(ignorar_id)
    sql += " ORDER BY id DESC LIMIT 1"
    return conn.execute(sql, parametros).fetchone()


def buscar_notas(conn: sqlite3.Connection, filme_id: int) -> list[sqlite3.Row]:
    return conn.execute("""
        SELECT nota, comentario, user_id, criado_em
        FROM ratings
        WHERE movie_id = ?
        ORDER BY nota DESC, criado_em ASC
    """, (filme_id,)).fetchall()


def buscar_preferencias_usuario(
    conn: sqlite3.Connection,
    guild_id: int | str,
    user_id: int | str,
) -> sqlite3.Row | None:
    return conn.execute("""
        SELECT
            p.favorite_movie_id,
            favorito.titulo AS favorito_titulo,
            favorito.ano AS favorito_ano,
            p.hated_movie_id,
            odiado.titulo AS odiado_titulo,
            odiado.ano AS odiado_ano
        FROM user_movie_preferences p
        LEFT JOIN movies favorito
            ON favorito.id = p.favorite_movie_id
            AND favorito.guild_id = p.guild_id
        LEFT JOIN movies odiado
            ON odiado.id = p.hated_movie_id
            AND odiado.guild_id = p.guild_id
        WHERE p.guild_id = ? AND p.user_id = ?
    """, (str(guild_id), str(user_id))).fetchone()


def salvar_preferencia_filme(
    conn: sqlite3.Connection,
    guild_id: int | str,
    user_id: int | str,
    filme_id: int,
    tipo: str,
) -> None:
    if tipo == "favorito":
        coluna = "favorite_movie_id"
    elif tipo == "odiado":
        coluna = "hated_movie_id"
    else:
        raise ValueError("Tipo de preferência inválido.")

    conn.execute(f"""
        INSERT INTO user_movie_preferences (guild_id, user_id, {coluna})
        VALUES (?, ?, ?)
        ON CONFLICT(guild_id, user_id)
        DO UPDATE SET {coluna} = excluded.{coluna}
    """, (str(guild_id), str(user_id), filme_id))


def apagar_preferencia_filme(
    conn: sqlite3.Connection,
    guild_id: int | str,
    user_id: int | str,
    tipo: str,
) -> bool:
    coluna = "favorite_movie_id" if tipo == "favorito" else "hated_movie_id"
    preferencias = buscar_preferencias_usuario(conn, guild_id, user_id)
    if not preferencias or preferencias[coluna] is None:
        return False
    conn.execute(
        f"UPDATE user_movie_preferences SET {coluna} = NULL WHERE guild_id = ? AND user_id = ?",
        (str(guild_id), str(user_id)),
    )
    return True


def montar_linhas_notas(notas: list[sqlite3.Row]) -> str:
    if not notas:
        return "Ainda não recebeu avaliações."

    notas_exibidas = notas[:MAX_LINHAS_NOTAS_EMBED]
    linhas = [
        f"• <@{row['user_id']}>: **{formatar_numero_avaliacao(row['nota'])}**"
        + (f" · {escapar(row['comentario'])}" if row["comentario"] else "")
        for row in notas_exibidas
    ]
    if len(notas) > MAX_LINHAS_NOTAS_EMBED:
        linhas.append(f"… e mais {len(notas) - MAX_LINHAS_NOTAS_EMBED} avaliação(ões).")
    return "\n".join(linhas)


# ---------- Catálogo ----------


def buscar_estatisticas_filme(filme_id: int) -> tuple[float, int]:
    with conectar() as conn:
        dados = conn.execute(
            """
            SELECT AVG(nota) AS media, COUNT(*) AS total
            FROM ratings
            WHERE movie_id = ?
            """,
            (filme_id,),
        ).fetchone()
    total = int(dados["total"] or 0)
    media = float(dados["media"] or 0)
    return media, total


def montar_embed_catalogo(
    filme: Any,
    imagem_url: str | None = None,
    *,
    media: float | None = None,
    total_notas: int | None = None,
) -> discord.Embed:
    if media is None or total_notas is None:
        media, total_notas = buscar_estatisticas_filme(int(filme["id"]))

    data_br = data_iso_para_br(filme["data_indicacao"])
    if total_notas:
        rotulo_avaliacoes = "avaliação" if total_notas == 1 else "avaliações"
        linha_nota = (
            f"{media_para_estrelas(media)} · "
            f"**{formatar_numero_avaliacao(media)}/10** · "
            f"{total_notas} {rotulo_avaliacoes}"
        )
    else:
        linha_nota = f"{media_para_estrelas(0)} · **sem avaliações**"

    embed = discord.Embed(
        title=titulo_com_ano(filme),
        description=(
            f"{linha_nota}{linha_plataformas(filme['plataformas'])}\n\n"
            f"Indicado por <@{filme['escolhido_por']}> em {data_br}"
        ),
        color=discord.Color.purple(),
    )
    url = imagem_url if imagem_url is not None else filme["imagem_url"]
    if url:
        embed.set_image(url=url)
    return embed


def resolver_caminho_poster(poster_path: str | None) -> Path | None:
    if not poster_path:
        return None
    caminho = Path(poster_path)
    return caminho if caminho.is_absolute() else POSTERS_DIR / caminho


async def salvar_poster_local(filme_id: int, poster_png: bytes) -> str:
    nome_arquivo = f"filme_{filme_id}.png"
    caminho = POSTERS_DIR / nome_arquivo
    await asyncio.to_thread(caminho.write_bytes, poster_png)
    return nome_arquivo


async def carregar_poster_local(poster_path: str | None) -> bytes | None:
    caminho = resolver_caminho_poster(poster_path)
    if caminho is None or not caminho.is_file():
        return None
    return await asyncio.to_thread(caminho.read_bytes)


def apagar_poster_local(poster_path: str | None) -> None:
    caminho = resolver_caminho_poster(poster_path)
    if caminho is None:
        return
    try:
        caminho.unlink(missing_ok=True)
    except OSError:
        logger.exception("Não foi possível apagar o pôster local %s", caminho)


async def obter_canal(canal_id: int) -> Any:
    canal = bot.get_channel(canal_id)
    if canal is None:
        canal = await bot.fetch_channel(canal_id)
    if not hasattr(canal, "send") or not hasattr(canal, "fetch_message"):
        raise TypeError("O canal configurado não aceita mensagens.")
    return canal


async def baixar_imagem(url: str) -> bytes:
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as sessao:
        async with sessao.get(url) as resposta:
            resposta.raise_for_status()
            dados = await resposta.read()

    if len(dados) > MAX_IMAGEM_ENTRADA_BYTES:
        raise ValueError("A imagem armazenada ultrapassa o limite permitido.")
    return dados


async def recuperar_imagem_de_mensagem(mensagem: discord.Message) -> bytes | None:
    """Recupera uma imagem anexada ou exibida em um embed antigo do catálogo."""
    if mensagem.attachments:
        try:
            return await mensagem.attachments[-1].read(use_cached=True)
        except (discord.HTTPException, OSError):
            logger.warning(
                "Não foi possível ler o anexo da mensagem antiga %s.",
                mensagem.id,
            )

    urls: list[str] = []
    for embed in mensagem.embeds:
        for midia in (embed.image, embed.thumbnail):
            for atributo in ("proxy_url", "url"):
                url = getattr(midia, atributo, None)
                if url and url not in urls:
                    urls.append(url)

    for url in urls:
        try:
            return await baixar_imagem(url)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            continue

    return None


def chave_url_imagem(url: str | None) -> str | None:
    if not url:
        return None
    partes = urlsplit(url)
    if not partes.netloc or not partes.path:
        return None
    return f"{partes.netloc.casefold()}{partes.path}"


async def mapear_mensagens_antigas_catalogo(
    canal: Any,
) -> tuple[dict[str, discord.Message], dict[str, discord.Message]]:
    """Relaciona títulos e URLs antigas às mensagens ainda existentes no canal."""
    mensagens_por_titulo: dict[str, discord.Message] = {}
    mensagens_por_imagem: dict[str, discord.Message] = {}
    async for mensagem in canal.history(limit=None, oldest_first=False):
        if bot.user is not None and mensagem.author.id != bot.user.id:
            continue
        for embed in mensagem.embeds:
            if embed.title:
                mensagens_por_titulo.setdefault(normalizar_titulo(embed.title), mensagem)
            for midia in (embed.image, embed.thumbnail):
                for atributo in ("url", "proxy_url"):
                    chave = chave_url_imagem(getattr(midia, atributo, None))
                    if chave:
                        mensagens_por_imagem.setdefault(chave, mensagem)
    return mensagens_por_titulo, mensagens_por_imagem


async def recuperar_e_salvar_poster(
    filme: Any,
    *,
    mensagem: discord.Message | None = None,
) -> tuple[bytes | None, str | None]:
    poster_path = filme["poster_path"] if "poster_path" in filme.keys() else None
    poster_png = await carregar_poster_local(poster_path)
    if poster_png is not None:
        return poster_png, poster_path

    conteudo: bytes | None = None
    if mensagem is not None:
        conteudo = await recuperar_imagem_de_mensagem(mensagem)
    elif filme["catalog_channel_id"] and filme["catalog_message_id"]:
        try:
            canal = await obter_canal(int(filme["catalog_channel_id"]))
            mensagem_antiga = await canal.fetch_message(int(filme["catalog_message_id"]))
            conteudo = await recuperar_imagem_de_mensagem(mensagem_antiga)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            conteudo = None

    if conteudo is None and filme["imagem_url"]:
        try:
            conteudo = await baixar_imagem(filme["imagem_url"])
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            logger.warning(
                "Não foi possível recuperar o pôster do filme %s pela URL armazenada.",
                filme["id"],
            )

    if conteudo is None:
        return None, poster_path

    try:
        poster_png = await asyncio.to_thread(_converter_poster_png, conteudo)
    except ValueError:
        logger.warning("O pôster armazenado do filme %s não é uma imagem válida.", filme["id"])
        return None, poster_path

    poster_path = await salvar_poster_local(int(filme["id"]), poster_png)
    with conectar() as conn:
        conn.execute(
            "UPDATE movies SET poster_path = ? WHERE id = ?",
            (poster_path, filme["id"]),
        )
    return poster_png, poster_path


async def sincronizar_catalogo(
    filme: Any,
    *,
    poster_png: bytes | None = None,
    recriar_mensagem: bool = False,
) -> tuple[str | None, str | None, str | None, str | None]:
    canal_id_texto = filme["catalog_channel_id"] or CATALOGO_CHANNEL_ID
    poster_path = filme["poster_path"] if "poster_path" in filme.keys() else None
    if not canal_id_texto:
        if poster_png is not None:
            poster_path = await salvar_poster_local(int(filme["id"]), poster_png)
        return (
            filme["catalog_channel_id"],
            filme["catalog_message_id"],
            filme["imagem_url"],
            poster_path,
        )

    canal = await obter_canal(int(canal_id_texto))
    mensagem = None
    if filme["catalog_message_id"]:
        try:
            mensagem = await canal.fetch_message(int(filme["catalog_message_id"]))
        except discord.NotFound:
            mensagem = None

    if poster_png is not None:
        poster_path = await salvar_poster_local(int(filme["id"]), poster_png)
    else:
        poster_png, poster_path = await recuperar_e_salvar_poster(filme, mensagem=mensagem)

    # Editar embeds que usam attachment:// pode fazer o Discord mostrar a imagem
    # também acima do embed. Por isso, edições recriam somente a publicação do filme.
    if mensagem is not None and recriar_mensagem:
        await mensagem.delete()
        mensagem = None

    media, total_notas = buscar_estatisticas_filme(int(filme["id"]))

    if poster_png is not None:
        arquivo = arquivo_poster(poster_png)
        embed = montar_embed_catalogo(
            filme,
            "attachment://poster.png",
            media=media,
            total_notas=total_notas,
        )
        if mensagem is None:
            mensagem = await canal.send(
                embed=embed,
                file=arquivo,
                allowed_mentions=ALLOWED_MENTIONS_NONE,
            )
        else:
            mensagem = await mensagem.edit(
                embed=embed,
                attachments=[arquivo],
                allowed_mentions=ALLOWED_MENTIONS_NONE,
            )
        imagem_url = mensagem.attachments[-1].url if mensagem.attachments else None
    else:
        embed = montar_embed_catalogo(
            filme,
            "",
            media=media,
            total_notas=total_notas,
        )
        if mensagem is None:
            mensagem = await canal.send(
                embed=embed,
                allowed_mentions=ALLOWED_MENTIONS_NONE,
            )
        else:
            mensagem = await mensagem.edit(
                embed=embed,
                attachments=[],
                allowed_mentions=ALLOWED_MENTIONS_NONE,
            )
        imagem_url = None

    return str(canal.id), str(mensagem.id), imagem_url, poster_path


async def apagar_mensagem_catalogo(filme: Any) -> None:
    if not filme["catalog_channel_id"] or not filme["catalog_message_id"]:
        return
    try:
        canal = await obter_canal(int(filme["catalog_channel_id"]))
        mensagem = await canal.fetch_message(int(filme["catalog_message_id"]))
        await mensagem.delete()
    except discord.NotFound:
        return


async def apagar_publicacoes_do_bot(canal: Any) -> int:
    apagadas = 0
    async for mensagem in canal.history(limit=None, oldest_first=False):
        if bot.user is not None and mensagem.author.id == bot.user.id:
            await mensagem.delete()
            apagadas += 1
            await asyncio.sleep(0.15)
    return apagadas


async def reconstruir_catalogo(guild_id: int | str) -> tuple[int, int, int]:
    if not CATALOGO_CHANNEL_ID:
        raise RuntimeError("DISCORD_CATALOGO_CHANNEL_ID não está configurado.")

    async with bot.catalogo_lock:
        canal = await obter_canal(int(CATALOGO_CHANNEL_ID))
        mensagens_por_titulo, mensagens_por_imagem = await mapear_mensagens_antigas_catalogo(canal)
        with conectar() as conn:
            filmes = conn.execute(
                """
                SELECT
                    m.*,
                    AVG(r.nota) AS media,
                    COUNT(r.id) AS total_notas
                FROM movies m
                LEFT JOIN ratings r ON r.movie_id = m.id
                WHERE m.guild_id = ?
                GROUP BY m.id
                ORDER BY m.id ASC
                """,
                (str(guild_id),),
            ).fetchall()

        preparados: list[tuple[dict[str, Any], bytes | None, str | None]] = []
        sem_poster = 0

        # Primeiro preserva todos os pôsteres. Só depois as mensagens antigas são apagadas.
        for filme in filmes:
            mensagem_legada = mensagens_por_titulo.get(
                normalizar_titulo(titulo_com_ano(filme))
            )
            if mensagem_legada is None:
                chave_imagem = chave_url_imagem(filme["imagem_url"])
                if chave_imagem:
                    mensagem_legada = mensagens_por_imagem.get(chave_imagem)
            poster_png, poster_path = await recuperar_e_salvar_poster(
                filme,
                mensagem=mensagem_legada,
            )
            if poster_png is None and filme["imagem_url"]:
                sem_poster += 1
            preparados.append((dict(filme), poster_png, poster_path))

        apagadas = await apagar_publicacoes_do_bot(canal)

        with conectar() as conn:
            conn.execute(
                """
                UPDATE movies
                SET catalog_channel_id = NULL, catalog_message_id = NULL
                WHERE guild_id = ?
                """,
                (str(guild_id),),
            )

        publicadas = 0
        for filme, poster_png, poster_path in preparados:
            total_notas = int(filme.get("total_notas") or 0)
            media = float(filme.get("media") or 0)

            if poster_png is not None:
                arquivo = arquivo_poster(poster_png)
                embed = montar_embed_catalogo(
                    filme,
                    "attachment://poster.png",
                    media=media,
                    total_notas=total_notas,
                )
                mensagem = await canal.send(
                    embed=embed,
                    file=arquivo,
                    allowed_mentions=ALLOWED_MENTIONS_NONE,
                )
                imagem_url = mensagem.attachments[-1].url if mensagem.attachments else None
            else:
                embed = montar_embed_catalogo(
                    filme,
                    "",
                    media=media,
                    total_notas=total_notas,
                )
                mensagem = await canal.send(
                    embed=embed,
                    allowed_mentions=ALLOWED_MENTIONS_NONE,
                )
                imagem_url = None

            with conectar() as conn:
                conn.execute(
                    """
                    UPDATE movies
                    SET catalog_channel_id = ?,
                        catalog_message_id = ?,
                        imagem_url = ?,
                        poster_path = ?
                    WHERE id = ? AND guild_id = ?
                    """,
                    (
                        str(canal.id),
                        str(mensagem.id),
                        imagem_url,
                        poster_path,
                        filme["id"],
                        str(guild_id),
                    ),
                )

            publicadas += 1
            await asyncio.sleep(0.35)

        logger.info(
            "Catálogo reconstruído: %s publicações, %s mensagens antigas apagadas, %s pôsteres ausentes.",
            publicadas,
            apagadas,
            sem_poster,
        )
        return publicadas, apagadas, sem_poster


# ---------- Autocomplete ----------


async def autocomplete_filmes(interaction: discord.Interaction, current: str):
    busca = f"%{normalizar_titulo(current)}%"
    with conectar() as conn:
        filmes = conn.execute("""
            SELECT id, titulo, ano
            FROM movies
            WHERE guild_id = ?
              AND titulo_normalizado LIKE ?
            ORDER BY titulo_normalizado ASC, ano DESC, id DESC
            LIMIT 25
        """, (str(interaction.guild_id), busca)).fetchall()

    return [
        app_commands.Choice(
            name=f"{filme['titulo']}{ano_txt(filme['ano'])}"[:100],
            value=str(filme["id"]),
        )
        for filme in filmes
    ]


# ---------- Bot ----------


class BotFilmes(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(intents=intents, allowed_mentions=ALLOWED_MENTIONS_NONE)
        self.tree = app_commands.CommandTree(self)
        self.catalogo_lock = asyncio.Lock()

    async def setup_hook(self):
        preparar_banco()
        self.tree.copy_global_to(guild=GUILD)
        await self.tree.sync(guild=GUILD)
        if not atualizacao_diaria_catalogo.is_running():
            atualizacao_diaria_catalogo.start()

    async def close(self):
        if atualizacao_diaria_catalogo.is_running():
            atualizacao_diaria_catalogo.cancel()
        await super().close()


bot = BotFilmes()

adicionar = app_commands.Group(name="adicionar", description="Adiciona itens ao MOTOCATÁLOGO.")
editar = app_commands.Group(name="editar", description="Edita itens do MOTOCATÁLOGO.")
apagar = app_commands.Group(name="apagar", description="Apaga dados do MOTOCATÁLOGO.")
dar = app_commands.Group(name="dar", description="Registra avaliações.")
ranking = app_commands.Group(name="ranking", description="Rankings do MOTOCATÁLOGO.")
perfil = app_commands.Group(name="perfil", description="Perfis e estatísticas pessoais.")
sorteio = app_commands.Group(name="sorteio", description="Sorteios do MOTOCATÁLOGO.")
catalogo = app_commands.Group(name="catalogo", description="Consultas do catálogo.")
minhas = app_commands.Group(name="minhas", description="Seus dados no MOTOCATÁLOGO.")
historico = app_commands.Group(name="historico", description="Histórico de alterações de notas.")


@tasks.loop(time=time(hour=0, minute=0, tzinfo=FUSO_LOCAL))
async def atualizacao_diaria_catalogo():
    try:
        await reconstruir_catalogo(GUILD_ID)
    except Exception:
        logger.exception("Falha na atualização diária do catálogo.")


@atualizacao_diaria_catalogo.before_loop
async def antes_da_atualizacao_diaria_catalogo():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    logger.info("Bot conectado como %s", bot.user)


@bot.tree.error
async def erro_comando(interaction: discord.Interaction, error: app_commands.AppCommandError):
    erro_original = getattr(error, "original", error)

    if isinstance(error, app_commands.MissingPermissions):
        await responder_erro(interaction, "Esse comando é exclusivo para administradores do servidor.")
        return
    if isinstance(error, app_commands.BotMissingPermissions):
        await responder_erro(
            interaction,
            "O bot não tem as permissões necessárias no canal. A Sabrina Carpenter não trabalha sem palco.",
        )
        return
    if isinstance(error, app_commands.TransformerError):
        await responder_erro(interaction, "Um dos valores enviados é inválido. Revise os campos do comando.")
        return
    if isinstance(erro_original, sqlite3.IntegrityError):
        await responder_erro(
            interaction,
            "Esse registro entra em conflito com outro já existente. Título e ano precisam formar uma combinação única.",
        )
        return

    logger.error(
        "Erro não tratado no comando %s",
        interaction.command.qualified_name if interaction.command else "desconhecido",
        exc_info=(type(erro_original), erro_original, erro_original.__traceback__),
    )
    await responder_erro(interaction, MENSAGEM_ERRO_GENERICO)


@bot.tree.command(name="ping", description="Testa se o bot está funcionando.")
async def ping(interaction: discord.Interaction):
    await responder(interaction, "Estou funcionando. Infelizmente para quem torcia contra.")


@bot.tree.command(
    name="filme",
    description="Mostra indicação, média e avaliações individuais de um filme.",
)
@app_commands.describe(filme="Digite o título e escolha o filme na lista.")
@app_commands.autocomplete(filme=autocomplete_filmes)
async def consultar_filme(interaction: discord.Interaction, filme: str):
    await interaction.response.defer(thinking=True)

    with conectar() as conn:
        dados_filme, erro = buscar_filme_por_id(conn, interaction.guild_id, filme)
        if erro:
            await responder_erro(interaction, erro)
            return
        notas = buscar_notas(conn, dados_filme["id"])

    media = sum(row["nota"] for row in notas) / len(notas) if notas else 0
    estrelas = media_para_estrelas(media)
    linhas_notas = montar_linhas_notas(notas)
    data_br = data_iso_para_br(dados_filme["data_indicacao"])

    embed = discord.Embed(
        title=titulo_com_ano(dados_filme),
        description=(
            f"Indicado por <@{dados_filme['escolhido_por']}> em {data_br}\n\n"
            f"**Avaliação**\n{estrelas}"
            f"{f' · média {formatar_numero_avaliacao(media)}' if notas else ' · sem notas'}"
            f"{linha_plataformas(dados_filme['plataformas'])}\n\n"
            f"Avaliações:\n{linhas_notas}"
        ),
        color=discord.Color.purple(),
    )
    poster_png: bytes | None = None
    try:
        poster_png, _ = await recuperar_e_salvar_poster(dados_filme)
    except Exception:
        logger.exception(
            "Não foi possível recuperar o pôster para a consulta do filme %s.",
            dados_filme["id"],
        )

    if poster_png is not None:
        embed.set_image(url="attachment://poster.png")
        await responder(
            interaction,
            embed=embed,
            file=arquivo_poster(poster_png),
        )
        return

    # Compatibilidade com registros antigos que ainda tenham apenas uma URL externa.
    if dados_filme["imagem_url"]:
        embed.set_image(url=dados_filme["imagem_url"])
    await responder(interaction, embed=embed)


@adicionar.command(name="filme", description="Adiciona um filme ao MOTOCATÁLOGO.")
@app_commands.describe(
    titulo="Nome do filme",
    ano="Ano de lançamento do filme",
    data="Data da indicação em DD/MM/AAAA",
    escolhido_por="Pessoa que indicou o filme",
    imagem="Pôster; será convertido para PNG em 480 × 720",
)
async def adicionar_filme(
    interaction: discord.Interaction,
    titulo: str,
    ano: int,
    data: str,
    escolhido_por: discord.Member | None = None,
    imagem: discord.Attachment | None = None,
):
    await interaction.response.defer(thinking=True, ephemeral=True)

    titulo_limpo, erro_titulo = validar_titulo(titulo)
    if erro_titulo:
        await responder_erro(interaction, erro_titulo)
        return
    erro_ano = validar_ano(ano)
    if erro_ano:
        await responder_erro(interaction, erro_ano)
        return
    data_iso, erro_data = data_br_para_iso(data)
    if erro_data:
        await responder_erro(interaction, erro_data)
        return
    poster_png, erro_imagem = await processar_poster(imagem)
    if erro_imagem:
        await responder_erro(interaction, erro_imagem)
        return

    indicador = escolhido_por or interaction.user
    guild_id = interaction.guild_id
    usuario_id = interaction.user.id

    async def concluir_adicao(
        interacao_seletor: discord.Interaction,
        plataformas_selecionadas: list[str],
    ):
        plataformas = serializar_plataformas(plataformas_selecionadas)
        salvar_usuario(interacao_seletor.user)
        salvar_usuario(indicador)

        with conectar() as conn:
            duplicado = buscar_filme_duplicado(conn, guild_id, titulo_limpo, ano)
            if duplicado:
                await interacao_seletor.edit_original_response(
                    content=(
                        f"Esse filme já está cadastrado: "
                        f"**{titulo_com_ano(duplicado)}**."
                    ),
                    embed=None,
                    view=None,
                    allowed_mentions=ALLOWED_MENTIONS_NONE,
                )
                return

            cursor = conn.execute("""
                INSERT INTO movies (
                    guild_id,
                    titulo,
                    titulo_normalizado,
                    ano,
                    escolhido_por,
                    cadastrado_por,
                    criado_em,
                    data_indicacao,
                    plataformas,
                    imagem_url
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                str(guild_id),
                titulo_limpo,
                normalizar_titulo(titulo_limpo),
                ano,
                str(indicador.id),
                str(usuario_id),
                agora(),
                data_iso,
                plataformas,
                imagem.url if imagem else None,
            ))
            filme_id = cursor.lastrowid
            dados_filme, _ = buscar_filme_por_id(conn, guild_id, filme_id)

        try:
            canal_id, mensagem_id, imagem_url, poster_path = await sincronizar_catalogo(
                dados_filme,
                poster_png=poster_png,
            )
        except Exception:
            logger.exception("Falha ao publicar o filme %s no canal de catálogo", filme_id)
            if CATALOGO_CHANNEL_ID:
                with conectar() as conn:
                    conn.execute("DELETE FROM movies WHERE id = ?", (filme_id,))
                await interacao_seletor.edit_original_response(
                    content=MENSAGEM_ERRO_GENERICO,
                    embed=None,
                    view=None,
                    allowed_mentions=ALLOWED_MENTIONS_NONE,
                )
                return
            canal_id = mensagem_id = None
            imagem_url = imagem.url if imagem else None
            poster_path = await salvar_poster_local(filme_id, poster_png) if poster_png else None

        with conectar() as conn:
            conn.execute("""
                UPDATE movies
                SET catalog_channel_id = ?, catalog_message_id = ?, imagem_url = ?, poster_path = ?
                WHERE id = ?
            """, (canal_id, mensagem_id, imagem_url, poster_path, filme_id))

        detalhe_catalogo = ""
        if canal_id:
            detalhe_catalogo = f"\nPublicado no canal <#{canal_id}>."
        elif not CATALOGO_CHANNEL_ID:
            detalhe_catalogo = "\nO canal de catálogo ainda não está configurado no `.env`."

        plataformas_txt = formatar_plataformas(plataformas)
        detalhe_plataformas = (
            f"\nDisponível em: **{plataformas_txt}**" if plataformas_txt else ""
        )

        await interacao_seletor.edit_original_response(
            content=(
                f"Filme adicionado: **{escapar(titulo_limpo)} ({ano})**\n"
                f"Indicado por: {indicador.mention} em {data_iso_para_br(data_iso)}."
                f"{detalhe_plataformas}"
                f"{detalhe_catalogo}"
            ),
            embed=None,
            view=None,
            allowed_mentions=ALLOWED_MENTIONS_NONE,
        )

    view = SelecaoPlataformasView(
        autor_id=interaction.user.id,
        selecionadas=[],
        ao_confirmar=concluir_adicao,
    )
    await interaction.edit_original_response(
        content=(
            "**Disponível em:** selecione uma ou mais plataformas abaixo.\n"
            "O campo é opcional; para deixar vazio, use **Salvar sem plataforma**."
        ),
        view=view,
        allowed_mentions=ALLOWED_MENTIONS_NONE,
    )
    view.mensagem = await interaction.original_response()


async def registrar_preferencia_filme(
    interaction: discord.Interaction,
    filme: str,
    tipo: str,
):
    salvar_usuario(interaction.user)
    with conectar() as conn:
        filme_encontrado, erro = buscar_filme_por_id(conn, interaction.guild_id, filme)
        if erro:
            await responder_erro(interaction, erro)
            return
        preferencias = buscar_preferencias_usuario(conn, interaction.guild_id, interaction.user.id)
        coluna_oposta = "hated_movie_id" if tipo == "favorito" else "favorite_movie_id"
        if preferencias and preferencias[coluna_oposta] == filme_encontrado["id"]:
            nome_oposto = "odiado" if tipo == "favorito" else "favorito"
            await responder_erro(
                interaction,
                f"Esse filme já está registrado como seu filme {nome_oposto}. "
                "Escolha outro para evitar um colapso de identidade cinéfila.",
            )
            return
        salvar_preferencia_filme(
            conn,
            interaction.guild_id,
            interaction.user.id,
            filme_encontrado["id"],
            tipo,
        )

    await responder(
        interaction,
        f"Filme {tipo} registrado no seu perfil cinéfilo.\n\n"
        f"**{titulo_com_ano(filme_encontrado)}**",
    )


@adicionar.command(name="filme-favorito", description="Atualiza seu filme favorito.")
@app_commands.describe(filme="Digite o título e escolha o filme na lista.")
@app_commands.autocomplete(filme=autocomplete_filmes)
async def adicionar_filme_favorito(interaction: discord.Interaction, filme: str):
    await registrar_preferencia_filme(interaction, filme, "favorito")


@adicionar.command(name="filme-odiado", description="Atualiza seu filme odiado.")
@app_commands.describe(filme="Digite o título e escolha o filme na lista.")
@app_commands.autocomplete(filme=autocomplete_filmes)
async def adicionar_filme_odiado(interaction: discord.Interaction, filme: str):
    await registrar_preferencia_filme(interaction, filme, "odiado")


@dar.command(name="nota", description="Dá ou atualiza sua avaliação para um filme.")
@app_commands.describe(
    filme="Digite o título e escolha o filme na lista.",
    nota="Avaliação de 0 a 10",
    comentario="Comentário opcional: até 2 palavras e 24 caracteres",
)
@app_commands.autocomplete(filme=autocomplete_filmes)
async def dar_nota(
    interaction: discord.Interaction,
    filme: str,
    nota: float,
    comentario: str = "",
):
    if not math.isfinite(nota) or nota < 0 or nota > 10:
        await responder_erro(interaction, "A avaliação precisa ser um número entre 0 e 10.")
        return
    comentario_validado, erro_comentario = validar_comentario(comentario)
    if erro_comentario:
        await responder_erro(interaction, erro_comentario)
        return

    salvar_usuario(interaction.user)
    instante = agora()
    with conectar() as conn:
        filme_encontrado, erro = buscar_filme_por_id(conn, interaction.guild_id, filme)
        if erro:
            await responder_erro(interaction, erro)
            return

        nota_anterior = conn.execute("""
            SELECT nota, comentario
            FROM ratings
            WHERE movie_id = ? AND user_id = ?
        """, (filme_encontrado["id"], str(interaction.user.id))).fetchone()
        acao = "atualizada" if nota_anterior else "criada"

        conn.execute("""
            INSERT INTO ratings (movie_id, user_id, nota, comentario, criado_em)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(movie_id, user_id)
            DO UPDATE SET
                nota = excluded.nota,
                comentario = excluded.comentario,
                criado_em = excluded.criado_em
        """, (
            filme_encontrado["id"],
            str(interaction.user.id),
            nota,
            comentario_validado,
            instante,
        ))
        conn.execute("""
            INSERT INTO rating_history (
                movie_id, user_id, nota, comentario, acao, registrado_em
            )
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            filme_encontrado["id"],
            str(interaction.user.id),
            nota,
            comentario_validado,
            acao,
            instante,
        ))
        media = conn.execute("""
            SELECT AVG(nota) AS media, COUNT(*) AS total
            FROM ratings
            WHERE movie_id = ?
        """, (filme_encontrado["id"],)).fetchone()

    await responder(
        interaction,
        f"Avaliação registrada.\n\n"
        f"**{titulo_com_ano(filme_encontrado)}**\n"
        f"Sua avaliação: **{avaliacao_formatada(nota)}**\n"
        f"Média atual: **{avaliacao_formatada(media['media'])}** [{media['total']}]",
    )


@apagar.command(name="nota", description="Apaga sua avaliação atual de um filme.")
@app_commands.describe(filme="Digite o título e escolha o filme na lista.", confirmar="Confirme a exclusão")
@app_commands.autocomplete(filme=autocomplete_filmes)
async def apagar_nota(interaction: discord.Interaction, filme: str, confirmar: bool = False):
    if not confirmar:
        await responder_erro(interaction, "Use o comando novamente com `confirmar: True`.")
        return

    with conectar() as conn:
        filme_encontrado, erro = buscar_filme_por_id(conn, interaction.guild_id, filme)
        if erro:
            await responder_erro(interaction, erro)
            return
        nota_atual = conn.execute("""
            SELECT nota, comentario
            FROM ratings
            WHERE movie_id = ? AND user_id = ?
        """, (filme_encontrado["id"], str(interaction.user.id))).fetchone()
        if not nota_atual:
            await responder_erro(interaction, "Você ainda não avaliou esse filme.")
            return
        conn.execute("""
            INSERT INTO rating_history (
                movie_id, user_id, nota, comentario, acao, registrado_em
            ) VALUES (?, ?, ?, ?, 'apagada', ?)
        """, (
            filme_encontrado["id"],
            str(interaction.user.id),
            nota_atual["nota"],
            nota_atual["comentario"],
            agora(),
        ))
        conn.execute(
            "DELETE FROM ratings WHERE movie_id = ? AND user_id = ?",
            (filme_encontrado["id"], str(interaction.user.id)),
        )

    await responder(
        interaction,
        f"Sua avaliação de **{titulo_com_ano(filme_encontrado)}** foi apagada. "
        "O histórico da mudança foi preservado.",
    )


async def apagar_preferencia(interaction: discord.Interaction, tipo: str):
    with conectar() as conn:
        apagou = apagar_preferencia_filme(conn, interaction.guild_id, interaction.user.id, tipo)
    if not apagou:
        await responder_erro(interaction, f"Você não possui filme {tipo} registrado.")
        return
    await responder(interaction, f"Seu filme {tipo} foi removido do perfil.")


@apagar.command(name="filme-favorito", description="Remove seu filme favorito do perfil.")
async def apagar_filme_favorito(interaction: discord.Interaction):
    await apagar_preferencia(interaction, "favorito")


@apagar.command(name="filme-odiado", description="Remove seu filme odiado do perfil.")
async def apagar_filme_odiado(interaction: discord.Interaction):
    await apagar_preferencia(interaction, "odiado")


@ranking.command(name="filmes", description="Ranking geral dos filmes avaliados.")
@app_commands.describe(minimo_notas="Mínimo de avaliações para o filme entrar.")
async def ranking_filmes(interaction: discord.Interaction, minimo_notas: int = 1):
    minimo_notas = max(1, minimo_notas)
    with conectar() as conn:
        filmes = conn.execute("""
            SELECT
                m.id,
                m.titulo,
                m.ano,
                AVG(r.nota) AS media,
                COUNT(r.id) AS total_notas
            FROM movies m
            JOIN ratings r ON r.movie_id = m.id
            WHERE m.guild_id = ?
            GROUP BY m.id
            HAVING COUNT(r.id) >= ?
            ORDER BY media DESC, total_notas DESC, m.id DESC
        """, (str(interaction.guild_id), minimo_notas)).fetchall()

    if not filmes:
        await responder(interaction, "Ainda não há filmes suficientes para esse ranking.")
        return

    categorias = {nome: [] for nome in CATEGORIAS}
    for posicao_geral, row in enumerate(filmes, start=1):
        categorias[categoria_por_media(row["media"])].append({
            "posicao_geral": posicao_geral,
            "titulo": row["titulo"],
            "ano": row["ano"],
            "media": row["media"],
            "total_notas": row["total_notas"],
        })

    blocos = []
    for nome_categoria, filmes_categoria in categorias.items():
        if not filmes_categoria:
            continue
        linhas = [
            f"{item['posicao_geral']}. **{escapar(item['titulo'])}{ano_txt(item['ano'])}** - "
            f"**{avaliacao_formatada(item['media'])}** [{item['total_notas']}]"
            for item in filmes_categoria[:MAX_FILMES_POR_CATEGORIA]
        ]
        if len(filmes_categoria) > MAX_FILMES_POR_CATEGORIA:
            linhas.append(f"… mais {len(filmes_categoria) - MAX_FILMES_POR_CATEGORIA} filme(s).")
        blocos.append(f"### {nome_categoria}\n\n" + "\n".join(linhas))

    embed = discord.Embed(description="\n\n".join(blocos), color=discord.Color.purple())
    embed.set_footer(
        text="Ranking histórico. Em empate de média, fica à frente o filme com mais avaliações."
    )
    await responder(interaction, embed=embed)


@ranking.command(
    name="cineastas",
    description="Ranking mensal de quem indicou pelo menos 4 filmes avaliados.",
)
async def ranking_cineastas(interaction: discord.Interaction):
    inicio, fim, rotulo = inicio_fim_mes_atual()
    with conectar() as conn:
        cineastas = conn.execute("""
            WITH medias_filmes AS (
                SELECT
                    m.id,
                    m.escolhido_por,
                    AVG(r.nota) AS media_filme
                FROM movies m
                JOIN ratings r ON r.movie_id = m.id
                WHERE m.guild_id = ?
                  AND m.data_indicacao >= ?
                  AND m.data_indicacao < ?
                GROUP BY m.id
            )
            SELECT
                escolhido_por AS discord_id,
                AVG(media_filme) AS media_cineasta,
                COUNT(id) AS total_filmes
            FROM medias_filmes
            GROUP BY escolhido_por
            HAVING COUNT(id) >= ?
            ORDER BY media_cineasta DESC, total_filmes DESC
            LIMIT 10
        """, (
            str(interaction.guild_id),
            inicio,
            fim,
            MIN_INDICACOES_RANKING_CINEASTAS,
        )).fetchall()

    if not cineastas:
        await responder(
            interaction,
            f"Ainda ninguém reuniu {MIN_INDICACOES_RANKING_CINEASTAS} indicações avaliadas em {rotulo}.",
        )
        return

    linhas = [
        f"{i}. <@{row['discord_id']}> - média **{avaliacao_formatada(row['media_cineasta'])}** "
        f"em {row['total_filmes']} filme(s)"
        for i, row in enumerate(cineastas, start=1)
    ]
    await responder(interaction, f"**Ranking mensal dos cineastas — {rotulo}**\n\n" + "\n".join(linhas))


@ranking.command(
    name="criticos",
    description="Mostra os críticos do mês com pelo menos 4 notas dadas.",
)
async def ranking_criticos(interaction: discord.Interaction):
    inicio, fim, rotulo = inicio_fim_mes_atual_utc()
    with conectar() as conn:
        pessoas = conn.execute("""
            SELECT
                r.user_id,
                AVG(r.nota) AS media_usuario,
                COUNT(r.id) AS total_avaliacoes
            FROM ratings r
            JOIN movies m ON m.id = r.movie_id
            WHERE m.guild_id = ?
              AND datetime(r.criado_em) >= datetime(?)
              AND datetime(r.criado_em) < datetime(?)
            GROUP BY r.user_id
            HAVING COUNT(r.id) >= ?
            ORDER BY media_usuario ASC, total_avaliacoes DESC
        """, (
            str(interaction.guild_id),
            inicio,
            fim,
            MIN_AVALIACOES_RANKING_CRITICOS,
        )).fetchall()

    if not pessoas:
        await responder(
            interaction,
            f"Ainda ninguém deu {MIN_AVALIACOES_RANKING_CRITICOS} notas em {rotulo}. Sem nota não tem humilhação pública.",
        )
        return

    mais_critico = pessoas[0]
    menos_critico = max(pessoas, key=lambda row: (row["media_usuario"], row["total_avaliacoes"]))
    embed = discord.Embed(
        title="Críticos do MOTOCATÁLOGO",
        description=f"Mês: **{rotulo}**",
        color=discord.Color.purple(),
    )
    embed.add_field(
        name="Mais crítico",
        value=(
            f"<@{mais_critico['user_id']}>\n"
            f"Média: **{avaliacao_formatada(mais_critico['media_usuario'])}** "
            f"em {mais_critico['total_avaliacoes']} avaliações.\n"
            f"{comentario_mais_critico(mais_critico['media_usuario'])}"
        ),
        inline=False,
    )
    embed.add_field(
        name="Menos crítico",
        value=(
            f"<@{menos_critico['user_id']}>\n"
            f"Média: **{avaliacao_formatada(menos_critico['media_usuario'])}** "
            f"em {menos_critico['total_avaliacoes']} avaliações.\n"
            f"{comentario_menos_critico(menos_critico['media_usuario'])}"
        ),
        inline=False,
    )
    if mais_critico["user_id"] == menos_critico["user_id"]:
        embed.set_footer(text="Só uma pessoa passou pelo filtro. Venceu e perdeu sozinha.")
    else:
        embed.set_footer(text=f"Mínimo: {MIN_AVALIACOES_RANKING_CRITICOS} avaliações no mês.")
    await responder(interaction, embed=embed)


@perfil.command(name="cinefilo", description="Mostra o perfil cinéfilo de uma pessoa.")
@app_commands.describe(pessoa="Pessoa do servidor. Se vazio, mostra o seu perfil.")
async def perfil_cinefilo(interaction: discord.Interaction, pessoa: discord.Member | None = None):
    pessoa = pessoa or interaction.user
    salvar_usuario(pessoa)
    with conectar() as conn:
        avaliacoes = conn.execute("""
            SELECT r.nota, r.comentario, r.criado_em, m.titulo, m.ano
            FROM ratings r
            JOIN movies m ON m.id = r.movie_id
            WHERE m.guild_id = ? AND r.user_id = ?
            ORDER BY r.criado_em DESC
        """, (str(interaction.guild_id), str(pessoa.id))).fetchall()
        total_indicados = conn.execute("""
            SELECT COUNT(*) AS total
            FROM movies
            WHERE guild_id = ? AND escolhido_por = ?
        """, (str(interaction.guild_id), str(pessoa.id))).fetchone()["total"]
        media_indicados = conn.execute("""
            WITH medias_filmes AS (
                SELECT AVG(r.nota) AS media_filme
                FROM movies m
                JOIN ratings r ON r.movie_id = m.id
                WHERE m.guild_id = ? AND m.escolhido_por = ?
                GROUP BY m.id
            )
            SELECT AVG(media_filme) AS media_geral FROM medias_filmes
        """, (str(interaction.guild_id), str(pessoa.id))).fetchone()["media_geral"]
        preferencias = buscar_preferencias_usuario(conn, interaction.guild_id, pessoa.id)

    if avaliacoes:
        total_avaliacoes = len(avaliacoes)
        notas_numericas = [float(row["nota"]) for row in avaliacoes]
        media_notas = sum(notas_numericas) / total_avaliacoes
        maior_nota = max(avaliacoes, key=lambda row: row["nota"])
        menor_nota = min(avaliacoes, key=lambda row: row["nota"])
        notas_altas = sum(1 for nota in notas_numericas if nota >= 8)
        notas_baixas = sum(1 for nota in notas_numericas if nota <= 4)
        notas_muito_altas = sum(1 for nota in notas_numericas if nota >= 9)
        notas_muito_baixas = sum(1 for nota in notas_numericas if nota <= 2)
        categorias_usuario: dict[str, int] = {}
        for row in avaliacoes:
            categoria = categoria_por_media(row["nota"])
            categorias_usuario[categoria] = categorias_usuario.get(categoria, 0) + 1
        categoria_mais_comum = max(categorias_usuario.items(), key=lambda item: item[1])[0]
        veredito = comentario_perfil_cinefilo(
            media_notas,
            total_avaliacoes,
            total_indicados,
            media_indicados,
            notas_altas,
            notas_baixas,
        )
    else:
        total_avaliacoes = 0
        media_notas = None
        maior_nota = menor_nota = None
        notas_altas = notas_baixas = notas_muito_altas = notas_muito_baixas = 0
        categoria_mais_comum = "sem avaliações ainda"
        veredito = comentario_perfil_cinefilo(None, 0, total_indicados, media_indicados)

    media_indicados_txt = (
        avaliacao_formatada(media_indicados)
        if media_indicados is not None
        else "sem filmes indicados avaliados"
    )
    filme_favorito_txt = (
        f"{escapar(preferencias['favorito_titulo'])}{ano_txt(preferencias['favorito_ano'])}"
        if preferencias and preferencias["favorite_movie_id"]
        else "não consta registro"
    )
    filme_odiado_txt = (
        f"{escapar(preferencias['odiado_titulo'])}{ano_txt(preferencias['odiado_ano'])}"
        if preferencias and preferencias["hated_movie_id"]
        else "não consta registro"
    )

    titulo_cinefilo = titulo_perfil_cinefilo(
        pessoa.display_name,
        total_avaliacoes,
        media_notas,
        pessoa.id,
        total_indicados=total_indicados,
        media_indicados=media_indicados,
        notas_altas=notas_altas,
        notas_baixas=notas_baixas,
        notas_muito_altas=notas_muito_altas,
        notas_muito_baixas=notas_muito_baixas,
    )
    embed = discord.Embed(
        title=f"Perfil cinéfilo: {escapar(titulo_cinefilo)}",
        color=discord.Color.purple(),
    )
    embed.add_field(
        name="Resumo",
        value=(
            f"Avaliações feitas: **{total_avaliacoes}**\n"
            f"Média das avaliações dadas: **"
            f"{avaliacao_formatada(media_notas) if media_notas is not None else 'sem avaliações'}**\n"
            f"Filmes indicados: **{total_indicados}**\n"
            f"Média dos filmes indicados: **{media_indicados_txt}**\n"
            f"Categoria mais comum: **{categoria_mais_comum}**"
        ),
        inline=False,
    )
    embed.add_field(name="Filme favorito", value=filme_favorito_txt, inline=True)
    embed.add_field(name="Filme odiado", value=filme_odiado_txt, inline=True)
    if maior_nota and menor_nota:
        embed.add_field(
            name="Extremos pessoais",
            value=(
                f"Maior nota\n**{titulo_com_ano(maior_nota)}**\n{media_para_estrelas(maior_nota['nota'])}\n\n"
                f"Menor nota\n**{titulo_com_ano(menor_nota)}**\n{media_para_estrelas(menor_nota['nota'])}"
            ),
            inline=False,
        )
    embed.add_field(name="Veredito", value=veredito, inline=False)
    await responder(interaction, embed=embed)


@sorteio.command(name="assistir", description="Sorteia um filme do catálogo que ainda não recebeu avaliações.")
async def sorteio_assistir(interaction: discord.Interaction):
    with conectar() as conn:
        filme_sorteado = conn.execute("""
            SELECT
                m.id,
                m.titulo,
                m.ano,
                m.imagem_url,
                m.escolhido_por,
                m.data_indicacao
            FROM movies m
            WHERE m.guild_id = ?
              AND NOT EXISTS (
                  SELECT 1 FROM ratings r WHERE r.movie_id = m.id
              )
            ORDER BY RANDOM()
            LIMIT 1
        """, (str(interaction.guild_id),)).fetchone()

    if not filme_sorteado:
        await responder(
            interaction,
            "Não há filmes sem avaliação no catálogo. Vocês assistiram tudo ou esqueceram de alimentar a lista.",
        )
        return

    embed = discord.Embed(
        title="Filme sorteado para assistir",
        description=(
            f"**{titulo_com_ano(filme_sorteado)}**\n"
            f"Indicado por <@{filme_sorteado['escolhido_por']}> em "
            f"{data_iso_para_br(filme_sorteado['data_indicacao'])}\n\n"
            f"{comentario_sorteio_assistir()}"
        ),
        color=discord.Color.purple(),
    )
    if filme_sorteado["imagem_url"]:
        embed.set_image(url=filme_sorteado["imagem_url"])
    await responder(interaction, embed=embed)


async def executar_atualizacao_catalogo(interaction: discord.Interaction) -> None:
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        publicadas, apagadas, sem_poster = await reconstruir_catalogo(interaction.guild_id)
    except RuntimeError as exc:
        await responder_erro(interaction, str(exc))
        return
    except Exception:
        logger.exception("Falha na atualização manual do catálogo.")
        await responder_erro(interaction, MENSAGEM_ERRO_GENERICO)
        return

    detalhe_poster = (
        f"\nPôsteres que não puderam ser recuperados: **{sem_poster}**."
        if sem_poster
        else ""
    )
    await responder(
        interaction,
        f"Catálogo atualizado.\n\n"
        f"Filmes publicados: **{publicadas}**\n"
        f"Mensagens antigas removidas: **{apagadas}**"
        f"{detalhe_poster}",
        ephemeral=True,
    )


@bot.tree.command(
    name="atualizar",
    description="Reconstrói o catálogo com as notas atuais. Exclusivo para administradores.",
)
@app_commands.checks.has_permissions(administrator=True)
async def atualizar(interaction: discord.Interaction):
    await executar_atualizacao_catalogo(interaction)


@catalogo.command(name="sem-avaliacao", description="Lista filmes que ainda não receberam nenhuma nota.")
async def catalogo_sem_avaliacao(interaction: discord.Interaction):
    with conectar() as conn:
        filmes = conn.execute("""
            SELECT m.id, m.titulo, m.ano, m.data_indicacao
            FROM movies m
            WHERE m.guild_id = ?
              AND NOT EXISTS (SELECT 1 FROM ratings r WHERE r.movie_id = m.id)
            ORDER BY m.data_indicacao ASC, m.titulo_normalizado ASC
        """, (str(interaction.guild_id),)).fetchall()

    if not filmes:
        await responder(interaction, "Todos os filmes cadastrados já receberam pelo menos uma avaliação.")
        return

    exibidos = filmes[:MAX_ITENS_LISTAGEM]
    linhas = [
        f"• **{titulo_com_ano(row)}** · indicado em {data_iso_para_br(row['data_indicacao'])}"
        for row in exibidos
    ]
    if len(filmes) > len(exibidos):
        linhas.append(f"… e mais {len(filmes) - len(exibidos)} filme(s).")
    embed = discord.Embed(
        title=f"Filmes sem avaliação — {len(filmes)}",
        description="\n".join(linhas),
        color=discord.Color.purple(),
    )
    await responder(interaction, embed=embed)


@minhas.command(name="avaliacoes", description="Mostra suas avaliações atuais.")
async def minhas_avaliacoes(interaction: discord.Interaction):
    with conectar() as conn:
        avaliacoes = conn.execute("""
            SELECT m.titulo, m.ano, r.nota, r.comentario, r.criado_em
            FROM ratings r
            JOIN movies m ON m.id = r.movie_id
            WHERE m.guild_id = ? AND r.user_id = ?
            ORDER BY datetime(r.criado_em) DESC
        """, (str(interaction.guild_id), str(interaction.user.id))).fetchall()

    if not avaliacoes:
        await responder(interaction, "Você ainda não avaliou nenhum filme.")
        return

    exibidas = avaliacoes[:MAX_ITENS_LISTAGEM]
    linhas = [
        f"• **{titulo_com_ano(row)}** — {avaliacao_formatada(row['nota'])}"
        + (f" · {escapar(row['comentario'])}" if row["comentario"] else "")
        for row in exibidas
    ]
    if len(avaliacoes) > len(exibidas):
        linhas.append(f"… e mais {len(avaliacoes) - len(exibidas)} avaliação(ões).")
    embed = discord.Embed(
        title=f"Minhas avaliações — {len(avaliacoes)}",
        description="\n".join(linhas),
        color=discord.Color.purple(),
    )
    await responder(interaction, embed=embed, ephemeral=True)


@historico.command(name="nota", description="Mostra as alterações de nota de uma pessoa para um filme.")
@app_commands.describe(
    filme="Digite o título e escolha o filme na lista.",
    pessoa="Pessoa consultada. Se vazio, usa você.",
)
@app_commands.autocomplete(filme=autocomplete_filmes)
async def historico_nota(
    interaction: discord.Interaction,
    filme: str,
    pessoa: discord.Member | None = None,
):
    pessoa = pessoa or interaction.user
    with conectar() as conn:
        filme_encontrado, erro = buscar_filme_por_id(conn, interaction.guild_id, filme)
        if erro:
            await responder_erro(interaction, erro)
            return
        eventos = conn.execute("""
            SELECT nota, comentario, acao, registrado_em
            FROM rating_history
            WHERE movie_id = ? AND user_id = ?
            ORDER BY datetime(registrado_em) DESC, id DESC
            LIMIT 30
        """, (filme_encontrado["id"], str(pessoa.id))).fetchall()

    if not eventos:
        await responder(interaction, f"Não há histórico de nota de {pessoa.mention} para esse filme.")
        return

    linhas = []
    for evento in eventos:
        data_evento = datetime.fromisoformat(evento["registrado_em"]).astimezone(FUSO_LOCAL)
        nota_txt = avaliacao_formatada(evento["nota"]) if evento["nota"] is not None else "sem nota"
        comentario_txt = f" · {escapar(evento['comentario'])}" if evento["comentario"] else ""
        linhas.append(
            f"• {data_evento.strftime('%d/%m/%Y %H:%M')} — **{evento['acao']}** — {nota_txt}{comentario_txt}"
        )

    embed = discord.Embed(
        title=f"Histórico: {titulo_com_ano(filme_encontrado)}",
        description=f"Pessoa: {pessoa.mention}\n\n" + "\n".join(linhas),
        color=discord.Color.purple(),
    )
    await responder(interaction, embed=embed)


@editar.command(name="filme", description="Edita um filme. Administradores editam tudo; autor edita o próprio registro.")
@app_commands.describe(
    filme="Digite o título e escolha o filme na lista.",
    novo_titulo="Novo título; deixe vazio para manter",
    novo_ano="Novo ano; deixe vazio para manter",
    nova_data="Nova data em DD/MM/AAAA; deixe vazio para manter",
    novo_indicador="Nova pessoa indicadora; deixe vazio para manter",
    nova_imagem="Novo pôster; será convertido para PNG em 480 × 720",
)
@app_commands.autocomplete(filme=autocomplete_filmes)
async def editar_filme(
    interaction: discord.Interaction,
    filme: str,
    novo_titulo: str | None = None,
    novo_ano: int | None = None,
    nova_data: str | None = None,
    novo_indicador: discord.Member | None = None,
    nova_imagem: discord.Attachment | None = None,
):
    await interaction.response.defer(thinking=True, ephemeral=True)
    with conectar() as conn:
        dados_antes, erro = buscar_filme_por_id(conn, interaction.guild_id, filme)
    if erro:
        await responder_erro(interaction, erro)
        return

    if not eh_admin(interaction) and str(dados_antes["cadastrado_por"]) != str(interaction.user.id):
        await responder_erro(
            interaction,
            "Você só pode editar filmes que cadastrou. Administradores podem editar qualquer registro.",
        )
        return

    titulo_final = dados_antes["titulo"]
    if novo_titulo is not None:
        titulo_final, erro_titulo = validar_titulo(novo_titulo)
        if erro_titulo:
            await responder_erro(interaction, erro_titulo)
            return

    ano_final = novo_ano if novo_ano is not None else dados_antes["ano"]
    if ano_final is None:
        await responder_erro(
            interaction,
            "Este é um registro antigo sem ano. Informe `novo_ano` para concluir a edição.",
        )
        return
    erro_ano = validar_ano(ano_final)
    if erro_ano:
        await responder_erro(interaction, erro_ano)
        return

    data_final_iso = dados_antes["data_indicacao"]
    if nova_data is not None:
        data_final_iso, erro_data = data_br_para_iso(nova_data)
        if erro_data:
            await responder_erro(interaction, erro_data)
            return

    poster_png, erro_imagem = await processar_poster(nova_imagem)
    if erro_imagem:
        await responder_erro(interaction, erro_imagem)
        return

    indicador_final_id = str(novo_indicador.id) if novo_indicador else dados_antes["escolhido_por"]
    if novo_indicador:
        salvar_usuario(novo_indicador)

    guild_id = interaction.guild_id
    plataformas_iniciais = chaves_plataformas(dados_antes["plataformas"])
    alterou_outros_campos = any(
        valor is not None
        for valor in (
            novo_titulo,
            novo_ano,
            nova_data,
            novo_indicador,
            nova_imagem,
        )
    )

    async def concluir_edicao(
        interacao_seletor: discord.Interaction,
        plataformas_selecionadas: list[str],
    ):
        plataformas_final = serializar_plataformas(plataformas_selecionadas)
        alterou_plataformas = set(plataformas_selecionadas) != set(plataformas_iniciais)

        if not alterou_outros_campos and not alterou_plataformas:
            await interacao_seletor.edit_original_response(
                content="Nenhuma alteração foi feita.",
                embed=None,
                view=None,
                allowed_mentions=ALLOWED_MENTIONS_NONE,
            )
            return

        with conectar() as conn:
            duplicado = buscar_filme_duplicado(
                conn,
                guild_id,
                titulo_final,
                ano_final,
                ignorar_id=dados_antes["id"],
            )
            if duplicado:
                await interacao_seletor.edit_original_response(
                    content=(
                        f"Já existe outro filme cadastrado como "
                        f"**{titulo_com_ano(duplicado)}**."
                    ),
                    embed=None,
                    view=None,
                    allowed_mentions=ALLOWED_MENTIONS_NONE,
                )
                return

        dados_novos = dict(dados_antes)
        dados_novos.update({
            "titulo": titulo_final,
            "titulo_normalizado": normalizar_titulo(titulo_final),
            "ano": ano_final,
            "escolhido_por": indicador_final_id,
            "data_indicacao": data_final_iso,
            "plataformas": plataformas_final,
        })

        try:
            canal_id, mensagem_id, imagem_url, poster_path = await sincronizar_catalogo(
                dados_novos,
                poster_png=poster_png,
                recriar_mensagem=True,
            )
        except Exception:
            logger.exception("Falha ao sincronizar edição do filme %s", dados_antes["id"])
            await interacao_seletor.edit_original_response(
                content=MENSAGEM_ERRO_GENERICO,
                embed=None,
                view=None,
                allowed_mentions=ALLOWED_MENTIONS_NONE,
            )
            return

        with conectar() as conn:
            conn.execute("""
                UPDATE movies
                SET
                    titulo = ?,
                    titulo_normalizado = ?,
                    ano = ?,
                    escolhido_por = ?,
                    data_indicacao = ?,
                    plataformas = ?,
                    imagem_url = ?,
                    poster_path = ?,
                    catalog_channel_id = ?,
                    catalog_message_id = ?
                WHERE id = ? AND guild_id = ?
            """, (
                titulo_final,
                normalizar_titulo(titulo_final),
                ano_final,
                indicador_final_id,
                data_final_iso,
                plataformas_final,
                imagem_url,
                poster_path,
                canal_id,
                mensagem_id,
                dados_antes["id"],
                str(guild_id),
            ))

        plataformas_antes_txt = formatar_plataformas(dados_antes["plataformas"])
        plataformas_agora_txt = formatar_plataformas(plataformas_final)
        linha_antes_plataformas = (
            f"\nDisponível em: {plataformas_antes_txt}" if plataformas_antes_txt else ""
        )
        linha_agora_plataformas = (
            f"\nDisponível em: {plataformas_agora_txt}" if plataformas_agora_txt else ""
        )

        embed = discord.Embed(title="Filme atualizado", color=discord.Color.purple())
        embed.add_field(
            name="Antes",
            value=(
                f"**{titulo_com_ano(dados_antes)}**\n"
                f"Indicado por <@{dados_antes['escolhido_por']}> em "
                f"{data_iso_para_br(dados_antes['data_indicacao'])}"
                f"{linha_antes_plataformas}"
            ),
            inline=False,
        )
        embed.add_field(
            name="Agora",
            value=(
                f"**{escapar(titulo_final)} ({ano_final})**\n"
                f"Indicado por <@{indicador_final_id}> em {data_iso_para_br(data_final_iso)}"
                f"{linha_agora_plataformas}"
            ),
            inline=False,
        )
        if nova_imagem:
            embed.add_field(
                name="Imagem",
                value="Pôster convertido e atualizado no catálogo.",
                inline=False,
            )
            if imagem_url:
                embed.set_image(url=imagem_url)

        await interacao_seletor.edit_original_response(
            content=None,
            embed=embed,
            view=None,
            allowed_mentions=ALLOWED_MENTIONS_NONE,
        )

    view = SelecaoPlataformasView(
        autor_id=interaction.user.id,
        selecionadas=plataformas_iniciais,
        ao_confirmar=concluir_edicao,
    )
    atuais_txt = formatar_plataformas(dados_antes["plataformas"])
    texto_atuais = atuais_txt if atuais_txt else "nenhuma plataforma registrada"
    await interaction.edit_original_response(
        content=(
            "**Disponível em:** selecione todas as plataformas em que o filme está disponível.\n"
            f"Registro atual: **{texto_atuais}**. As opções atuais já vêm marcadas.\n"
            "Para remover todas, use **Salvar sem plataforma**."
        ),
        view=view,
        allowed_mentions=ALLOWED_MENTIONS_NONE,
    )
    view.mensagem = await interaction.original_response()


@apagar.command(name="filme", description="Apaga um filme e todas as avaliações. Exclusivo para administradores.")
@app_commands.describe(filme="Digite o título e escolha o filme na lista.", confirmar="Confirme a exclusão")
@app_commands.autocomplete(filme=autocomplete_filmes)
@app_commands.checks.has_permissions(administrator=True)
async def apagar_filme(interaction: discord.Interaction, filme: str, confirmar: bool = False):
    if not confirmar:
        await responder_erro(interaction, "Use o comando novamente com `confirmar: True`.")
        return

    await interaction.response.defer(thinking=True, ephemeral=True)
    with conectar() as conn:
        dados_filme, erro = buscar_filme_por_id(conn, interaction.guild_id, filme)
        if erro:
            await responder_erro(interaction, erro)
            return
        total_notas = conn.execute(
            "SELECT COUNT(*) AS total FROM ratings WHERE movie_id = ?",
            (dados_filme["id"],),
        ).fetchone()["total"]

    try:
        await apagar_mensagem_catalogo(dados_filme)
    except Exception:
        logger.exception("Falha ao apagar mensagem de catálogo do filme %s", dados_filme["id"])
        await responder_erro(interaction, MENSAGEM_ERRO_GENERICO)
        return

    with conectar() as conn:
        conn.execute(
            "DELETE FROM movies WHERE id = ? AND guild_id = ?",
            (dados_filme["id"], str(interaction.guild_id)),
        )
    apagar_poster_local(dados_filme["poster_path"])

    await responder(
        interaction,
        f"Filme apagado.\n\n**{titulo_com_ano(dados_filme)}**\n"
        f"Avaliações apagadas junto: **{total_notas}**\nEnterrado sem velório.",
        ephemeral=True,
    )


for grupo in (
    adicionar,
    editar,
    apagar,
    dar,
    ranking,
    perfil,
    sorteio,
    catalogo,
    minhas,
    historico,
):
    bot.tree.add_command(grupo)


if __name__ == "__main__":
    bot.run(TOKEN, log_handler=None)
