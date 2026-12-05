# Voz da Victorique

Abra o aplicativo pelo `run.bat` e vá a **Configurações → Voz**. Em **Instalação**, instale o pacote OmniVoice ou Faster Whisper e acompanhe o progresso dos downloads. O Chatterbox e os pesos alternativos do OmniVoice também podem ser instalados ali. **Localizar modelos e componentes** permite usar arquivos já presentes em outra pasta.

Em **Síntese**, use **Testar OmniVoice** no Laboratório para ouvir o perfil escolhido. **Selecionar OmniVoice** configura o motor para as próximas falas. Use **Ativar síntese de voz** e **Reprodução automática** se quiser ouvir as respostas do chat. O perfil **Victorique (referências existentes)** continua disponível no Chatterbox em instalações com as amostras do Laboratório.

Ao criar um perfil com referência, use **Importar e transcrever**. O Whisper local detecta o idioma da amostra e preenche a transcrição para revisão. Para reutilizar um WAV que já está na pasta privada, selecione-o em **Amostras já importadas**. **Transcrever referência** também permite repetir uma tentativa após instalar ou configurar o Whisper.

Em **Reconhecimento**, escolha o microfone e o idioma. Você pode testar gravando uma frase ou selecionando um arquivo. No chat, o botão do microfone insere a transcrição na caixa de mensagem. O envio automático e a retenção de gravações são opções independentes.

Com a reprodução automática ativa, a voz pode começar a partir da primeira frase completa. O chat mostra se a fala está na fila, em síntese ou em reprodução. A síntese pode esperar por memória disponível ou pela tradução quando o idioma da voz difere do idioma da resposta. O contador de tokens mostra uma estimativa durante o fluxo e usa os números informados pelo motor assim que chegam.

## Ambientes locais

- A aplicação usa SoundDevice para o microfone e para a reprodução. As dependências da aplicação estão em `requirements.txt`.
- O Chatterbox Multilingual 0.1.7 usa `.venv-voice`, os pesos de `data/voice/models` e as amostras de `data/voice/references`. O serviço usa uma porta local disponível durante a sessão. Em caso de erro na síntese, consulte `data/voice/service.log`.
- O Faster Whisper 1.2.1 com CTranslate2 4.9.1 usa `.venv-stt`. O modelo multilíngue fica em `data/audio/whisper`. A interface permite alterar a pasta do modelo. A variável `ASSISTANT_WHISPER_PYTHON` permite indicar outro ambiente. Após cada pedido, o processo de transcrição é encerrado.
- O instalador prepara a CLI portátil e os pesos GGUF. Para manter o modelo carregado, compile o servidor residente com `scripts/build_omnivoice_server.py` conforme o README. A variante `--vulkan` oferece aceleração na GPU, e o modo automático preserva margem para o modelo de chat. O servidor autenticado transmite áudio PCM e mantém o modelo em memória enquanto o OmniVoice está em uso. Com Ollama local e o dispositivo em **Automático**, a primeira fala pode aguardar até 10 segundos por VRAM. Ao concluir a resposta, a Victorique libera o modelo de chat quando a voz precisa desse espaço. Se a GPU continuar ocupada, a síntese usa a CPU. O dispositivo escolhido e a latência do primeiro trecho ficam registrados em `data/voice/omnivoice.log`. Na abertura, o OmniVoice tenta sintetizar uma frase silenciosa na GPU quando há VRAM. O primeiro pedido de conversa tem prioridade sobre esse aquecimento. O chat libera o texto assim que chega o primeiro áudio ou quando o limite de espera se esgota.
- Em **Desempenho e processamento**, a opção **Reutilizar prévias de voz** permite guardar prévias reproduzíveis no cache local. O botão de limpeza remove os arquivos. As falas do chat não são armazenadas nesse cache.
