import json
import os
import logging
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Optional
import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ConversationHandler,
    ChatMemberHandler,
    ContextTypes,
    filters,
)

# ================= CONFIGURAÇÕES VIA AMBIENTE =================
TOKEN = os.environ.get("TOKEN")
ADMIN_ID_RAW = os.environ.get("ADMIN_ID")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GIST_ID = os.environ.get("GIST_ID")

if not all([TOKEN, ADMIN_ID_RAW, GITHUB_TOKEN, GIST_ID]):
    raise ValueError("Configure TOKEN, ADMIN_ID, GITHUB_TOKEN e GIST_ID nas variáveis de ambiente.")

ADMIN_ID = int(ADMIN_ID_RAW)
GIST_FILENAME = "dados_bot.json"
GIST_API_URL = f"https://api.github.com/gists/{GIST_ID}"
GIST_HEADERS = {
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}
# ==============================================================

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

FOTO, TEXTO, BOTAO_TEXTO, BOTAO_LINK = range(4)
_CACHE_DADOS: Optional[dict] = None


# ---------- SERVIDOR HTTP PARA O RENDER WEB SERVICE ----------

class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Bot Telegram ativo!")

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()

    def log_message(self, format, *args):
        # Evita poluir os logs do Render a cada verificação de status
        pass


def iniciar_servidor_web():
    porta = int(os.environ.get("PORT", 10000))
    servidor = HTTPServer(("0.0.0.0", porta), HealthCheckHandler)
    logging.info(f"Servidor HTTP iniciado na porta {porta}...")
    servidor.serve_forever()


# ---------- PERSISTÊNCIA NO GITHUB GIST ----------

def _estrutura_padrao(dados: Optional[dict] = None) -> dict:
    base = dados if isinstance(dados, dict) else {}
    base.setdefault("mensagens", [])
    base.setdefault("destinos", {})
    base.setdefault("indice", 0)
    base.setdefault("intervalo", 60)
    base.setdefault("ativo", False)
    base.setdefault("fixar", True)
    return base


def carregar_dados(forcar_remoto: bool = False) -> dict:
    global _CACHE_DADOS
    if _CACHE_DADOS is not None and not forcar_remoto:
        return _CACHE_DADOS

    try:
        resp = httpx.get(GIST_API_URL, headers=GIST_HEADERS, timeout=15.0)
        resp.raise_for_status()
        arquivos = resp.json().get("files", {})

        arquivo_info = arquivos.get(GIST_FILENAME) or next(iter(arquivos.values()), None)
        conteudo = arquivo_info.get("content", "{}") if arquivo_info else "{}"
        dados_lidos = json.loads(conteudo)
        _CACHE_DADOS = _estrutura_padrao(dados_lidos)
        logging.info("Dados carregados com sucesso do GitHub Gist.")
    except Exception as e:
        logging.error(f"Erro ao carregar dados do Gist: {e}")
        if _CACHE_DADOS is None:
            _CACHE_DADOS = _estrutura_padrao()

    return _CACHE_DADOS


def salvar_dados(dados: dict) -> None:
    global _CACHE_DADOS
    _CACHE_DADOS = dados

    payload = {
        "files": {
            GIST_FILENAME: {
                "content": json.dumps(dados, ensure_ascii=False, indent=2)
            }
        }
    }

    try:
        resp = httpx.patch(GIST_API_URL, headers=GIST_HEADERS, json=payload, timeout=15.0)
        resp.raise_for_status()
        logging.info("Backup salvo no GitHub Gist.")
    except Exception as e:
        logging.error(f"Erro ao salvar dados no Gist: {e}")


# ---------- DETECÇÃO AUTOMÁTICA DE GRUPOS E CANAIS ----------

async def detectar_grupo_ou_canal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    evento = update.my_chat_member
    if not evento:
        return

    chat = evento.chat
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL):
        return

    novo_status = evento.new_chat_member.status
    dados = carregar_dados()
    chat_id_str = str(chat.id)
    titulo = chat.title or "Sem nome"

    if novo_status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR):
        if chat_id_str not in dados["destinos"]:
            dados["destinos"][chat_id_str] = titulo
            salvar_dados(dados)
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"✅ Novo destino identificado e salvo no Gist:\n"
                    f"<b>{titulo}</b>\n"
                    f"ID: <code>{chat_id_str}</code>"
                ),
                parse_mode=ParseMode.HTML,
            )
    elif novo_status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
        if chat_id_str in dados["destinos"]:
            del dados["destinos"][chat_id_str]
            salvar_dados(dados)
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=f"⚠️ O bot foi removido de <b>{titulo}</b>. Destino removido da lista.",
                parse_mode=ParseMode.HTML,
            )


async def vincular_manual(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        return

    chat = update.effective_chat
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.message.reply_text("Use este comando dentro de um grupo.")
        return

    dados = carregar_dados()
    dados["destinos"][str(chat.id)] = chat.title or "Grupo"
    salvar_dados(dados)
    await update.message.reply_text("✅ Grupo vinculado e salvo na nuvem.")


# ---------- MOTOR DE DISPARO, ALTERNÂNCIA E FIXAÇÃO ----------

async def enviar_proxima_mensagem(context: ContextTypes.DEFAULT_TYPE):
    dados = carregar_dados()
    mensagens = dados["mensagens"]
    destinos = dados["destinos"]

    if not mensagens or not destinos:
        return

    indice = dados["indice"] % len(mensagens)
    msg = mensagens[indice]
    deve_fixar = dados.get("fixar", True)

    teclado = InlineKeyboardMarkup([
        [InlineKeyboardButton(text=msg["btn_texto"], url=msg["btn_link"])]
    ])

    for chat_id_str, nome in list(destinos.items()):
        try:
            chat_id = int(chat_id_str)
            if msg["foto"]:
                enviada = await context.bot.send_photo(
                    chat_id=chat_id,
                    photo=msg["foto"],
                    caption=msg["texto"],
                    parse_mode=ParseMode.HTML,
                    reply_markup=teclado,
                )
            else:
                enviada = await context.bot.send_message(
                    chat_id=chat_id,
                    text=msg["texto"],
                    parse_mode=ParseMode.HTML,
                    reply_markup=teclado,
                )

            if deve_fixar:
                try:
                    await context.bot.pin_chat_message(
                        chat_id=chat_id,
                        message_id=enviada.message_id,
                        disable_notification=True,
                    )
                except Exception as pin_err:
                    logging.warning(
                        f"Enviado em {nome} ({chat_id_str}), mas sem permissão para fixar: {pin_err}"
                    )

        except Exception as e:
            logging.error(f"Erro ao enviar para {nome} ({chat_id_str}): {e}")

    dados["indice"] = (indice + 1) % len(mensagens)
    salvar_dados(dados)


def agendar_disparos(job_queue, minutos: int):
    for job in job_queue.get_jobs_by_name("disparo_auto"):
        job.schedule_removal()

    job_queue.run_repeating(
        enviar_proxima_mensagem,
        interval=minutos * 60,
        first=5,
        name="disparo_auto",
    )


# ---------- PAINEL DO ADMINISTRADOR ----------

async def painel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dados = carregar_dados()
    status = "🟢 Ligado" if dados["ativo"] else "🔴 Pausado"
    fixar_status = "📌 Sim" if dados.get("fixar", True) else "Não"
    texto = (
        f"<b>Painel de Divulgação (Nuvem Gist)</b>\n\n"
        f"Status: {status}\n"
        f"Intervalo: {dados['intervalo']} min\n"
        f"Fixar ao enviar: {fixar_status}\n"
        f"Mensagens salvas: {len(dados['mensagens'])}\n"
        f"Grupos/Canais ativos: {len(dados['destinos'])}\n\n"
        f"<b>Comandos:</b>\n"
        f"/nova - Cadastrar nova mensagem (foto + texto + botão)\n"
        f"/listar - Ver mensagens cadastradas\n"
        f"/remover 1 - Apagar a mensagem nº 1\n"
        f"/destinos - Ver grupos/canais identificados\n"
        f"/rem_destino ID - Remover um grupo/canal\n"
        f"/intervalo 30 - Definir intervalo em minutos\n"
        f"/fixar - Ativar ou desativar fixação automática\n"
        f"/ligar - Iniciar envios alternados\n"
        f"/pausar - Pausar envios\n"
        f"/testar - Disparar a próxima mensagem agora\n"
        f"/sincronizar - Recarregar dados direto do Gist"
    )
    await update.message.reply_text(texto, parse_mode=ParseMode.HTML)


async def sincronizar_gist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dados = carregar_dados(forcar_remoto=True)
    if dados["ativo"] and context.job_queue:
        agendar_disparos(context.job_queue, dados["intervalo"])
    elif context.job_queue:
        for job in context.job_queue.get_jobs_by_name("disparo_auto"):
            job.schedule_removal()

    await update.message.reply_text(
        f"🔄 Sincronizado com o Gist!\n"
        f"Mensagens: {len(dados['mensagens'])} | Destinos: {len(dados['destinos'])}"
    )


async def alternar_fixar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dados = carregar_dados()
    novo_estado = not dados.get("fixar", True)
    dados["fixar"] = novo_estado
    salvar_dados(dados)

    if novo_estado:
        await update.message.reply_text("📌 Fixação automática <b>ativada</b>.", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text("📌 Fixação automática <b>desativada</b>.", parse_mode=ParseMode.HTML)


async def iniciar_nova(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📸 <b>Passo 1/4:</b> Envie a <b>imagem</b> da mensagem.\n"
        "(Ou digite /pular para enviar só texto. /cancelar para sair)",
        parse_mode=ParseMode.HTML,
    )
    return FOTO


async def receber_foto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["foto"] = update.message.photo[-1].file_id
    await update.message.reply_text(
        "✍️ <b>Passo 2/4:</b> Envie o <b>texto</b> da mensagem (pode usar negrito, itálico e emojis):",
        parse_mode=ParseMode.HTML,
    )
    return TEXTO


async def pular_foto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["foto"] = None
    await update.message.reply_text(
        "✍️ <b>Passo 2/4:</b> Sem imagem. Envie o <b>texto</b> da mensagem:",
        parse_mode=ParseMode.HTML,
    )
    return TEXTO


async def receber_texto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    texto_formatado = update.message.text_html
    if context.user_data.get("foto") and len(update.message.text) > 1024:
        await update.message.reply_text(
            "⚠️ Mensagens com imagem aceitam no máximo 1024 caracteres. Envie um texto menor:"
        )
        return TEXTO

    context.user_data["texto"] = texto_formatado
    await update.message.reply_text(
        "🔘 <b>Passo 3/4:</b> Qual texto vai aparecer no <b>botão</b>?\n"
        "Exemplo: <code>Acessar Plataforma 🚀</code>",
        parse_mode=ParseMode.HTML,
    )
    return BOTAO_TEXTO


async def receber_botao_texto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["btn_texto"] = update.message.text.strip()
    await update.message.reply_text(
        "🔗 <b>Passo 4/4:</b> Envie o <b>link</b> completo do botão (começando com https://):",
        parse_mode=ParseMode.HTML,
    )
    return BOTAO_LINK


async def receber_botao_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    link = update.message.text.strip()
    if not link.startswith(("http://", "https://")):
        await update.message.reply_text("⚠️ Link inválido. Envie começando com http:// ou https://")
        return BOTAO_LINK

    dados = carregar_dados()
    dados["mensagens"].append({
        "foto": context.user_data.get("foto"),
        "texto": context.user_data["texto"],
        "btn_texto": context.user_data["btn_texto"],
        "btn_link": link,
    })
    salvar_dados(dados)
    context.user_data.clear()

    await update.message.reply_text(
        f"✅ Mensagem #{len(dados['mensagens'])} salva na nuvem!\n"
        f"Use /testar para conferir ou /ligar para iniciar a rotação."
    )
    return ConversationHandler.END


async def cancelar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("❌ Cadastro cancelado.")
    return ConversationHandler.END


async def listar_mensagens(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dados = carregar_dados()
    if not dados["mensagens"]:
        await update.message.reply_text("Nenhuma mensagem cadastrada. Use /nova para adicionar.")
        return

    linhas = ["<b>Mensagens na fila de rotação:</b>\n"]
    for i, m in enumerate(dados["mensagens"], start=1):
        tem_foto = "🖼️ Com foto" if m["foto"] else "📝 Só texto"
        resumo = m["texto"][:50].replace("\n", " ")
        linhas.append(f"<b>{i}.</b> [{tem_foto}] {resumo}...\n   Botão: {m['btn_texto']} → {m['btn_link']}")

    await update.message.reply_text(
        "\n\n".join(linhas), parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


async def remover_mensagem(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Use: /remover numero (ex: /remover 1)")
        return

    idx = int(context.args[0]) - 1
    dados = carregar_dados()
    if 0 <= idx < len(dados["mensagens"]):
        dados["mensagens"].pop(idx)
        dados["indice"] = 0
        salvar_dados(dados)
        await update.message.reply_text(f"🗑️ Mensagem #{idx + 1} removida.")
    else:
        await update.message.reply_text("Número não encontrado. Confira com /listar.")


async def listar_destinos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dados = carregar_dados()
    if not dados["destinos"]:
        await update.message.reply_text(
            "Nenhum grupo/canal registrado ainda.\n"
            "Adicione o bot como <b>administrador</b> no canal ou grupo.",
            parse_mode=ParseMode.HTML,
        )
        return

    linhas = ["<b>Grupos e Canais cadastrados:</b>\n"]
    for cid, nome in dados["destinos"].items():
        linhas.append(f"• <b>{nome}</b> — ID: <code>{cid}</code>")
    await update.message.reply_text("\n".join(linhas), parse_mode=ParseMode.HTML)


async def remover_destino(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Use: /rem_destino ID (veja o ID em /destinos)")
        return

    cid = context.args[0]
    dados = carregar_dados()
    if cid in dados["destinos"]:
        nome = dados["destinos"].pop(cid)
        salvar_dados(dados)
        await update.message.reply_text(f"🗑️ Destino <b>{nome}</b> removido.", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text("ID não encontrado na lista.")


async def definir_intervalo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].isdigit() or int(context.args[0]) < 1:
        await update.message.reply_text("Use: /intervalo minutos (ex: /intervalo 30)")
        return

    minutos = int(context.args[0])
    dados = carregar_dados()
    dados["intervalo"] = minutos
    salvar_dados(dados)

    if dados["ativo"]:
        agendar_disparos(context.job_queue, minutos)

    await update.message.reply_text(
        f"⏱️ Intervalo atualizado para a cada <b>{minutos} minuto(s)</b>.",
        parse_mode=ParseMode.HTML,
    )


async def ligar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dados = carregar_dados()
    if not dados["mensagens"]:
        await update.message.reply_text("⚠️ Cadastre pelo menos uma mensagem com /nova primeiro.")
        return
    if not dados["destinos"]:
        await update.message.reply_text("⚠️ Adicione o bot em um grupo ou canal primeiro.")
        return

    dados["ativo"] = True
    salvar_dados(dados)
    agendar_disparos(context.job_queue, dados["intervalo"])
    await update.message.reply_text(f"🟢 Disparos ligados! Enviando a cada {dados['intervalo']} minuto(s).")


async def pausar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dados = carregar_dados()
    dados["ativo"] = False
    salvar_dados(dados)

    for job in context.job_queue.get_jobs_by_name("disparo_auto"):
        job.schedule_removal()

    await update.message.reply_text("🔴 Disparos automáticos pausados.")


async def testar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dados = carregar_dados()
    if not dados["mensagens"] or not dados["destinos"]:
        await update.message.reply_text("⚠️ Precisa ter ao menos 1 mensagem (/nova) e 1 destino (/destinos).")
        return

    await enviar_proxima_mensagem(context)
    await update.message.reply_text("🚀 Disparo de teste enviado e fixado nos destinos!")


def main():
    # Inicia o servidor HTTP em segundo plano para atender a porta do Render
    threading.Thread(target=iniciar_servidor_web, daemon=True).start()

    app = Application.builder().token(TOKEN).build()
    somente_admin = filters.User(user_id=ADMIN_ID) & filters.ChatType.PRIVATE

    conv_nova = ConversationHandler(
        entry_points=[CommandHandler("nova", iniciar_nova, filters=somente_admin)],
        states={
            FOTO: [
                MessageHandler(filters.PHOTO & somente_admin, receber_foto),
                CommandHandler("pular", pular_foto, filters=somente_admin),
            ],
            TEXTO: [MessageHandler(filters.TEXT & ~filters.COMMAND & somente_admin, receber_texto)],
            BOTAO_TEXTO: [MessageHandler(filters.TEXT & ~filters.COMMAND & somente_admin, receber_botao_texto)],
            BOTAO_LINK: [MessageHandler(filters.TEXT & ~filters.COMMAND & somente_admin, receber_botao_link)],
        },
        fallbacks=[CommandHandler("cancelar", cancelar, filters=somente_admin)],
    )

    app.add_handler(conv_nova)
    app.add_handler(CommandHandler(["start", "painel"], painel, filters=somente_admin))
    app.add_handler(CommandHandler("listar", listar_mensagens, filters=somente_admin))
    app.add_handler(CommandHandler("remover", remover_mensagem, filters=somente_admin))
    app.add_handler(CommandHandler("destinos", listar_destinos, filters=somente_admin))
    app.add_handler(CommandHandler("rem_destino", remover_destino, filters=somente_admin))
    app.add_handler(CommandHandler("intervalo", definir_intervalo, filters=somente_admin))
    app.add_handler(CommandHandler("fixar", alternar_fixar, filters=somente_admin))
    app.add_handler(CommandHandler("ligar", ligar, filters=somente_admin))
    app.add_handler(CommandHandler("pausar", pausar, filters=somente_admin))
    app.add_handler(CommandHandler("testar", testar, filters=somente_admin))
    app.add_handler(CommandHandler("sincronizar", sincronizar_gist, filters=somente_admin))

    app.add_handler(ChatMemberHandler(detectar_grupo_ou_canal, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CommandHandler("vincular", vincular_manual))

    dados = carregar_dados(forcar_remoto=True)
    if dados["ativo"] and app.job_queue:
        agendar_disparos(app.job_queue, dados["intervalo"])

    logging.info("Bot iniciado e conectado ao GitHub Gist...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
