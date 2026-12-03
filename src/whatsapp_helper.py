import os
import sys
from urllib.parse import quote_plus
import re

# --- Ajuste de Path (Importante) ---
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(CURRENT_DIR) # Sobe um nível (de /src para /ProspectorLocal)
sys.path.append(BASE_DIR)

try:
    from config import logger
except ImportError:
    import logging
    logger = logging.getLogger(__name__)
    logger.warning("Não foi possível importar 'config.logger'. Usando logger padrão.")


def limpar_telefone(telefone: str) -> str:
    """
    Limpa e formata o número de telefone.
    Remove caracteres não numéricos e garante o DDI 55 (Brasil).
    """
    if not telefone:
        return ""
    
    # Remove tudo que não for dígito
    numeros = re.sub(r'\D', '', telefone)
    
    # Remove o '0' inicial de operadora, se houver (ex: 011...)
    if len(numeros) == 12 and numeros.startswith('0'):
        numeros = numeros[1:]
        
    # Garante o DDI 55
    if len(numeros) <= 11: # Formato local (ex: 11988887777)
        if not numeros.startswith('55'):
            numeros = '55' + numeros
            
    # Remove DDI 55 duplicado (caso tenha vindo +55 55 11...)
    if numeros.startswith('5555'):
        numeros = numeros[2:]
            
    return numeros

def gerar_link_wa(telefone: str, mensagem: str) -> str:
    """
    Cria um link seguro de 'wa.me' com a mensagem codificada para URL.

    Args:
        telefone (str): O número de telefone do lead.
        mensagem (str): A mensagem de prospecção (texto puro).

    Returns:
        str: A URL completa do wa.me.
    """
    try:
        telefone_limpo = limpar_telefone(telefone)
        if not telefone_limpo:
            logger.warning(f"Tentativa de gerar link WA com telefone inválido: {telefone}")
            return "#" # Retorna um link morto
            
        # Codifica a mensagem para ser segura em uma URL
        mensagem_encodada = quote_plus(mensagem)
        
        link = f"https://wa.me/{telefone_limpo}?text={mensagem_encodada}"
        logger.info(f"Link 'wa.me' gerado para o telefone {telefone_limpo}")
        return link
        
    except Exception as e:
        logger.error(f"Erro ao gerar link 'wa.me': {e}")
        return "#"

# --- Bloco de Teste ---
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO) # Necessário se 'config' não for encontrado
    
    teste_tel = "(011) 98877-6655"
    teste_msg = "Olá, tudo bem?\nVi seu perfil!"
    
    link = gerar_link_wa(teste_tel, teste_msg)
    
    logger.info(f"Telefone Original: {teste_tel}")
    logger.info(f"Telefone Limpo: {limpar_telefone(teste_tel)}")
    logger.info(f"Link Gerado: {link}")