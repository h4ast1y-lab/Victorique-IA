# Victorique

Assistente pessoal para Windows com chat, documentos, ferramentas, voz local e uma personagem na área de trabalho. Os dados de conversas, perfis, configurações e documentos ficam no computador, na pasta `data/`.

## Requisitos

- Windows 10 ou 11, WebView2 e Python 3.12 ou 3.13 de 64 bits. O projeto também foi executado com Python 3.15 nesta máquina. Alguns componentes opcionais têm versões próprias de Python.
- Pelo menos um motor de conversa, como [Ollama](https://ollama.com/), llama.cpp, Claude Code, Codex ou uma API compatível com Chat Completions.
- Memória RAM e, se aplicável, VRAM suficientes para o modelo escolhido. Voz e modelo de texto podem ficar carregados simultaneamente.
- Para PDFs digitalizados, [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki) é opcional. Instale os idiomas que pretende reconhecer.

## Instalação

Extraia o pacote no Windows e abra `Instalar.bat`. Escolha a pasta e clique em **Verificar** ou **Instalar / reparar**. O assistente procura um Python de 64 bits e o WebView2. Se faltarem, usa o WinGet para instalá-los. Também prepara o ambiente Python, verifica as bibliotecas e cria um atalho no menu Iniciar. A instalação do Ollama é opcional. Marque **Baixar modelo visual Qwen 3.5 4B** se quiser analisar imagens localmente. Essa opção instala o Ollama se faltar e baixa o modelo apenas se ele ainda não estiver no computador. A opção **Instalar llama.cpp para CPU** baixa e verifica o servidor oficial e suas bibliotecas. O GGUF é escolhido separadamente. Marque **Instalar visão no llama.cpp** para baixar o Qwen 3.5 9B e seu projetor verificados (até 6,5 GB). O assistente reaproveita o GGUF correspondente quando já está instalado. A opção **Instalar OmniVoice e seus pesos** prepara a voz portátil e baixa os arquivos que faltarem. Escolha o perfil de voz e os outros modelos dentro da Victorique.

Em computadores sem WinGet, instale [Python](https://www.python.org/downloads/windows/) e [WebView2](https://developer.microsoft.com/microsoft-edge/webview2/) pelos instaladores oficiais e execute a verificação novamente.

Para instalar manualmente, abra um terminal na pasta do projeto:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Para usar o Ollama, instale o aplicativo e baixe um modelo compatível com a capacidade do computador:

```powershell
ollama pull qwen2.5-coder:7b
```

Abra `run.bat`, selecione **Local · Ollama** no chat e escolha o modelo em **Configurações → Modelo e respostas**. O inicializador tenta iniciar o serviço Ollama. A opção `--no-ollama` impede essa inicialização. A primeira carga de um modelo pode demorar.

Para usar llama.cpp, instale `llama-server.exe` e um modelo GGUF compatível. Configure os caminhos no arquivo `.env`, ao lado de `run.py`. O executável e o modelo não são incluídos no repositório:

```dotenv
LLAMA_CPP_SERVER_EXE=C:\caminho\para\llama-server.exe
LLAMA_CPP_MODEL_PATH=C:\caminho\para\modelo.gguf
```

Sem esses valores, a Victorique procura o servidor em `llama.cpp` dentro da pasta do usuário ou no diretório de dados instalado pelo assistente e o modelo em `llama.cpp/models/Qwen_Qwen3.5-9B-IQ4_XS.gguf`. `LLAMA_CPP_DIR`, `LLAMA_CPP_N_CTX`, `LLAMA_CPP_N_GPU_LAYERS` e `ASSISTANT_LLAMA_CPP_AUTO_START` permitem ajustar diretório, contexto, camadas da GPU e inicialização. O tamanho de contexto salvo em Preferências também se aplica ao llama.cpp.

Outras formas de abrir:

```powershell
.\.venv\Scripts\python.exe run.py --browser
.\.venv\Scripts\python.exe run.py --server
.\.venv\Scripts\python.exe run.py --no-ollama
```

A interface local usa `127.0.0.1:8765` por padrão. Em `run.bat`, o serviço Ollama local é reiniciado quando disponível. O llama.cpp é carregado quando seu modo está selecionado.

## Modos de conversa

- **Ollama e llama.cpp** usam modelos locais. O catálogo de ferramentas é reduzido conforme o pedido e as chamadas protegidas passam pelo mecanismo de autorização do aplicativo.
- **Claude Code** usa o SDK incluído nas dependências. É necessário configurar o acesso à Anthropic.
- **Codex** usa o executável Codex instalado e autenticado separadamente.
- **API personalizada** aceita endpoints compatíveis com Chat Completions. Configure URL, modelo e chave em **Configurações → Modelo e respostas**. A chave é protegida com o mecanismo do Windows. Cada provedor pode oferecer recursos diferentes.

Claude Code, Codex, APIs externas e ferramentas de internet podem enviar conteúdo ao serviço correspondente. Analise a configuração e as permissões antes de usá-los.

## Imagens e tela

Anexe, arraste ou cole uma imagem no chat. O botão de captura pede que você escolha uma janela ou tela, adiciona uma imagem à bandeja de anexos e encerra a captura. Revise a imagem e só então envie a pergunta. Na janela desktop sem o seletor de captura, use **Win + Shift + S** para recortar a área e **Ctrl + V** no campo da mensagem.

Use Claude Code, Codex, um modelo Ollama com visão ou uma API compatível com imagens. Em uma instalação local do Ollama, se o modelo selecionado só aceitar texto e o Qwen 3.5 4B estiver instalado, a Victorique usa o Qwen para o turno com imagem. No llama.cpp-server, configure `LLAMA_CPP_MMPROJ` no `.env` com o caminho para o projetor multimodal correspondente ao GGUF. O projetor do Qwen 3.5 9B instalado pelo assistente é detectado automaticamente. O projetor roda na CPU por padrão. Para usar a GPU, configure `LLAMA_CPP_MMPROJ_GPU=1`. Se o llama.cpp estiver sem projetor, o turno com imagem pode ser enviado ao Qwen 3.5 4B do Ollama local, quando instalado. Nos motores externos, o anexo é enviado ao provedor com o turno.

## Documentos e histórico

A área **Documentos** guarda arquivos e indexa trechos no banco local. Na conversa, a busca retorna trechos pequenos e permite novas consultas por palavras-chave e páginas. Anexos são vinculados à conversa. A busca combina palavras-chave e similaridade semântica quando o documento tem embeddings disponíveis. Anexos curtos também podem receber embeddings em lote. Se o motor de embeddings estiver indisponível, a busca por palavras-chave continua disponível. Uma revisão integral de um arquivo longo percorre seus trechos em lotes.

As conversas completas permanecem salvas. Nos modos locais, o histórico enviado ao modelo é reduzido conforme um orçamento aproximado de tokens. Pensamento profundo e intensidade podem ser escolhidos no chat. A implementação e o controle de raciocínio variam conforme o motor. Editar uma mensagem ou regenerar uma resposta abre uma variação com o histórico anterior e os anexos do turno. Em **Configurações**, a pesquisa automática na web pode ser habilitada nos modos local e API compatível. Ela envia a pergunta factual ao serviço de busca e apresenta links das fontes.

## Voz e reconhecimento

Em **Configurações → Voz**, a área de instalação baixa os componentes do OmniVoice e do Faster Whisper quando solicitados. Os modelos, runtimes e referências ficam em `data/` e não são distribuídos neste repositório. O Chatterbox é opcional e usa um ambiente Python separado. Instalação, transcrição e prévia dependem de espaço em disco e de permissões do Windows.

Crie um perfil, importe uma amostra autorizada, revise sua transcrição e selecione o perfil antes de ativar a reprodução automática. O texto é segmentado para que a voz possa começar durante a resposta. Quando necessário, a tradução usa o modelo local configurado e aguarda a disponibilidade dele. A fala filtra os blocos de pensamento.

O pacote portátil instalado automaticamente oferece a CLI OmniVoice. Para manter o modelo de voz carregado entre falas, compile o servidor persistente para CPU e, se houver GPU compatível, também a variante Vulkan. Instale o compilador C++ do Visual Studio, CMake, Ninja e Git, abra o terminal de desenvolvimento x64 do Visual Studio e execute:

```powershell
.\.venv\Scripts\python.exe scripts\build_omnivoice_server.py
```

Para adicionar o servidor acelerado, instale o [Vulkan SDK](https://vulkan.lunarg.com/sdk/home) e execute:

```powershell
.\.venv\Scripts\python.exe scripts\build_omnivoice_server.py --vulkan
```

O script usa revisões fixadas do OmniVoice e ggml, aplica o patch local de autenticação e instala cada variante em um arquivo separado. Em **Voz e reconhecimento**, **Automático** usa Vulkan quando consegue medir VRAM livre suficiente e recorre à CPU quando o carregamento na GPU falha ou falta memória. A tela mostra o dispositivo efetivo após o modelo carregar. Ao encerrar a Victorique, o processo residente é encerrado.

A opção **Reutilizar prévias de voz**, desativada por padrão, salva prévias reproduzíveis do OmniVoice no cache local. O botão **Limpar cache de voz** exclui esses arquivos. Falas comuns do chat não são armazenadas nesse cache.

## Configurações, dados e segurança

O aplicativo mantém suas preferências no SQLite. `data/` pode conter conversas, documentos, gravações e perfis privados. Faça backup dessa pasta quando necessário e mantenha-a fora do repositório. `.env`, ambientes virtuais, chaves, modelos, arquivos de áudio e executáveis estão ignorados pelo Git. A API personalizada protege a chave usando a conta Windows que a salvou.

Leia os pedidos de autorização antes de aprovar ações. O modo Turbo altera o comportamento de algumas permissões e pode executar ações habilitadas sem pedir confirmação individual.

## Desenvolvimento

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Os testes usam dados temporários. Alguns testes de integração exigem um Ollama ativo e estão marcados como `live_ollama`. Para executar os demais:

```powershell
.\.venv\Scripts\python.exe -m pytest -q -m "not live_ollama"
```

Antes de publicar, revise as alterações com `git status` e `git diff`, confirme que os arquivos novos desejados foram adicionados e verifique que nenhum dado privado foi incluído. A publicação e o commit são feitos separadamente pelo responsável pelo repositório.
