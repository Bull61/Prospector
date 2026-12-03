import os
import sys
import google.generativeai as genai

# --- Ajuste de Path ---
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(CURRENT_DIR)
sys.path.append(BASE_DIR)

try:
    from config import GEMINI_API_KEY, logger
except ImportError:
    import logging
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger(__name__)
    GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')

# --- Configuração da API ---
if GEMINI_API_KEY:
    try:
        genai.configure(api_key=GEMINI_API_KEY)
    except Exception as e:
        logger.error(f"Erro ao configurar Gemini: {e}")
        GEMINI_API_KEY = None

# --- Prompt Base: A Isca de Valor (Low Friction) ---
PROMPT_BASE = """
Você é um Consultor de Crescimento Digital especializado em negócios locais no Brasil.
Sua função é iniciar conversas no WhatsApp com donos de empresas.
NÃO aja como um vendedor desesperado. Aja como um parceiro de negócios local.

**Regras de Ouro:**
1. NUNCA invente que viu um erro específico (ex: "bio sem link") a menos que seja um fato genérico do nicho.
2. Use letras minúsculas em partes estratégicas para parecer digitado à mão (naturalidade).
3. O objetivo é APENAS saber se eles estão aceitando novos clientes ou querem crescer.
4. Mantenha a mensagem abaixo de 300 caracteres.
5. SEM hashtags. SEM emojis exagerados (máximo 1).
"""

PROMPT_USER_MAIN = """
**Contexto:**
Estou prospectando empresas do nicho **{nicho}** na cidade de **{cidade}**.
O nome do negócio é **{nome_negocio}**.
O Instagram deles é **{instagram_handle}**.

**Sua Tarefa:**
Escreva uma mensagem de abordagem (Cold Message) seguindo esta estrutura:
1. **Quebra de Padrão:** Comece citando a cidade e o nicho para mostrar que não é spam em massa (ex: "Vi que vocês são referência em pizzaria aqui em Campinas").
2. **A Isca de Valor:** Diga que você criou uma estratégia específica para [Nicho] atrair mais clientes da região pelo Instagram.
3. **Micro-Compromisso:** Pergunte se pode enviar um áudio ou um texto curto explicando a ideia. (Não peça reunião).

**Tom de voz:** Casual, direto, brasileiro.

**Gere apenas a mensagem:**
"""

PROMPT_SEM_IG = """
Você é um Especialista em Presença Digital Local.
Seu tom é de curiosidade e ajuda, não de cobrança.
"""

PROMPT_USER_NO_IG = """
**Dados do Lead:**
- Nome do Negócio: {nome_negocio}
- Cidade/Região: {cidade}
- Nicho: {nicho}

**Situação:**
Eu tentei encontrar o Instagram deles para marcar em uma lista de recomendação da cidade, mas não encontrei ou estava muito difícil de achar.

**Sua Tarefa:**
Escreva uma mensagem curta de WhatsApp (máximo 2 linhas).
1. Diga que estava buscando por [{nicho} em {cidade}] e não achou o perfil deles facilmente.
2. Pergunte se eles estão atendendo pelo Instagram ou se é só presencial.
3. O objetivo é fazer eles responderem confirmando que "não têm" ou "está desatualizado".

**Gere apenas a mensagem:**
"""

# --- NOVO: Prompt de Follow-up (A Cobrança Suave) ---

PROMPT_FOLLOWUP = """
Você é um humano ocupado verificando o WhatsApp.
O cliente {nome_negocio} não respondeu sua mensagem anterior enviada há 2 dias.

**Tarefa:**
Escreva uma mensagem de "bump" (reapresentação) extremamente curta e casual.
Estilo: "Parece que minha mensagem se perdeu por aí" ou "Só para garantir que chegou aí".

**Regras:**
1. Máximo 10 palavras.
2. Zero pressão de venda.
3. Pareça que você está apenas organizando sua agenda.

**Exemplo de tom:** "Opa, conseguiram ver isso?" ou "Faz sentido eu mandar a ideia ou deixamos pra próxima?"

**Gere apenas a mensagem:**
"""

def gerar_mensagem_ia(nome_negocio: str, instagram_handle: str = None) -> str:
    """
    Gera uma mensagem de prospecção (Contato Inicial).
    """
    if not GEMINI_API_KEY:
        logger.error("API Key do Gemini ausente.")
        return "Olá! Vi seu negócio e gostaria de conversar sobre marketing."

    try:
        if instagram_handle and instagram_handle.lower() not in ['n/a', 'none', '', 'sem instagram']:
            prompt_final = PROMPT_BASE + PROMPT_USER_MAIN.format(nicho="negócio local", cidade="sua região", nome_negocio=nome_negocio, instagram_handle=instagram_handle)
            logger.info(f"Gerando Isca de Valor (Com IG) para: {nome_negocio}")
        else:
            prompt_final = PROMPT_SEM_IG + PROMPT_USER_NO_IG.format(nicho="negócio local", cidade="sua região", nome_negocio=nome_negocio)
            logger.info(f"Gerando Isca de Curiosidade (Sem IG) para: {nome_negocio}")
        
        model = genai.GenerativeModel('gemini-2.5-flash')
        response = model.generate_content(prompt_final)
        mensagem_gerada = response.text.strip().replace('"', '').replace("'", "")
        return mensagem_gerada

    except Exception as e:
        logger.error(f"Erro no Gemini: {e}")
        return f"Olá {nome_negocio}, vi seu perfil e tenho uma ideia para melhorar suas vendas. Posso compartilhar?"

def gerar_followup_mensagem(nome_negocio: str) -> str:
    """
    Gera uma mensagem de Follow-up (Segundo Contato).
    """
    if not GEMINI_API_KEY:
        return "Olá, conseguiram ver minha mensagem anterior?"

    try:
        prompt_final = PROMPT_FOLLOWUP.format(nome_negocio=nome_negocio)
        logger.info(f"Gerando Follow-up para: {nome_negocio}")
        
        model = genai.GenerativeModel('gemini-2.5-flash')
        response = model.generate_content(prompt_final)
        mensagem_gerada = response.text.strip().replace('"', '').replace("'", "")
        return mensagem_gerada

    except Exception as e:
        logger.error(f"Erro no Gemini (Follow-up): {e}")
        return "Opa, só conferindo se viram minha mensagem acima!"

# --- Teste Rápido ---
if __name__ == "__main__":
    # Simulação
    print("--- Teste Inicial ---")
    print(gerar_mensagem_ia("Hamburgueria do João", "joao_burgers"))
    print("\n--- Teste Follow-up ---")
    print(gerar_followup_mensagem("Hamburgueria do João"))