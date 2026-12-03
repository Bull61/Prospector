# ProspectorLocal - Ferramenta de Prospecção B2B Local

## Visão Geral do Projeto

O **ProspectorLocal** é uma aplicação web local (rodando em sua máquina) projetada para automatizar o processo de prospecção de leads para serviços de social media. O software transforma uma simples busca no Google Maps em um funil de vendas organizado, utilizando Inteligência Artificial para personalizar o primeiro contato.

### Recursos Principais
* **Scraping Inteligente:** Coleta Nome, Telefone e o link do Instagram de negócios locais (usando Playwright).
* **Sistema de Campanhas:** Segmenta leads por projeto (ex: "Pastelarias DF") para manter os dados organizados e as métricas focadas.
* **Geração de Isca de Valor:** Utiliza a API do Gemini para criar mensagens de prospecção personalizadas baseadas no nome do negócio.
* **Dashboard de Funil:** Usa Chart.js para visualizar a saúde do seu funil (Leads Novos, Contatados, etc.) em tempo real.
* **Contato Seguro:** Usa links `wa.me` (WhatsApp Click-to-Chat) para iniciar o contato sem risco de banimento por automação direta.

### Arquitetura do Projeto

A aplicação segue uma arquitetura modular de Backend/Frontend, usando os seguintes componentes:

| Componente | Função | Tecnologia |
| :--- | :--- | :--- |
| **Backend** | Servidor, API Routes, Logic | Python (Flask) |
| **Motor** | Scraping e Coleta de Dados | Python (Playwright) |
| **I.A.** | Geração de Mensagens Personalizadas | Google Gemini API |
| **Banco de Dados** | Armazenamento de Leads e Status | SQLite (Arquivo `data/prospector.db`) |
| **Frontend** | Interface de Usuário (Dashboard) | HTML (All-in-One), TailwindCSS, Chart.js |

## 🛠️ Ativação do Ambiente (Setup)

Siga os passos abaixo para ativar e rodar a aplicação em seu ambiente local.

### Pré-requisitos
* **Python:** Versão 3.8 ou superior.
* **Git:** Instalado em sua máquina.
* **API Key:** Uma chave de API do Google Gemini (você pode gerar uma gratuitamente no site oficial).

### Passo 1: Clonar o Repositório
```bash
git clone [SEU_LINK_DO_REPOSITÓRIO]
cd ProspectorLocal

### Criar e Ativar o Ambiente Virtual

python3 -m venv venv
source venv/bin/activate  # No Linux/macOS
.\venv\Scripts\activate   # No Windows (CMD)

### Instalar Dependências

pip install -r requirements.txt

Nota sobre Playwright: A instalação acima já inclui o Playwright. Agora você precisa instalar os drivers dos navegadores: playwright install

### Configurar a Chave de API

O projeto usa o arquivo .env para manter sua chave de API segura.

Crie um novo arquivo chamado .env na pasta raiz do projeto.

Adicione sua chave de API nele no formato abaixo (substituindo SUA_CHAVE_AQUI):

# .env
GEMINI_API_KEY=SUA_CHAVE_AQUI

### Rodar a Aplicação

Inicie o servidor Flask a partir do arquivo principal:

# Se você estiver usando o ambiente virtual, rode:
python app.py

Guia de Uso do Funil
Iniciar uma Campanha: No painel de controle, no campo "Nome da Campanha", digite um nome específico (Ex: "Lanchonetes_RiachoFundo").

Buscar: Preencha "Nicho" e "Localização" e clique em "Buscar".

O servidor rodará o prospector.py em segundo plano, raspará os dados e salvará no banco.

Análise: O Dashboard (Chart.js) será atualizado automaticamente, mostrando a saúde da sua campanha.

Contato: Na Tabela de Resultados, clique no botão "Contatar".

O servidor acionará o Gemini para gerar a mensagem personalizada.

O navegador abrirá uma nova aba do WhatsApp Web com a mensagem pronta para envio.

O status do lead será automaticamente atualizado para "contatado".
