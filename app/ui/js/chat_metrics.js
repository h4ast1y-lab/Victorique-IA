(() => {
  const format = new Intl.NumberFormat('pt-BR');

  function tokens(body) {
    const line = document.createElement('div');
    line.className = 'chat-turn-metrics';
    line.title = 'A entrada inclui o contexto enviado ao modelo. ≈ indica estimativa.';
    body.insertBefore(line, body.querySelector('.msg-actions'));
    let input = 0;
    let output = 0;
    let units = 0;
    let measured = false;
    const inputByRequest = [];

    function render() {
      const estimate = Math.ceil(units / 4);
      const generated = (estimate ? '≈' : '') + format.format(output + estimate);
      const value = (measured ? format.format(input) + ' entrada · ' : '') + generated + ' tokens gerados';
      if (line.textContent !== value) line.textContent = value;
    }
    render();
    return event => {
      if (event.type === 'usage') {
        input += event.input_tokens;
        inputByRequest.push(event.input_tokens);
        line.title = 'Entrada por chamada: ' + inputByRequest.map(value => format.format(value)).join(' + ') +
          '. Inclui instruções, ferramentas, mensagem e contexto. ≈ indica estimativa.';
        output += event.output_tokens;
        units = 0;
        measured = true;
      } else if (event.type === 'token' || event.type === 'reasoning') {
        units += (event.content || '').replace(/[\u3040-\u30ff\u3400-\u9fff]/g, 'xxxx').length;
      } else {
        return;
      }
      render();
    };
  }

  function voice(element, state) {
    const device = state.device?.startsWith('Vulkan') ? ' na GPU' : state.device === 'CPU' ? ' na CPU' : '';
    const label = state.generating && state.playing ? 'Gerando voz' + device + ' e reproduzindo' :
      state.generating ? 'Gerando voz' + device : state.paused ? 'Voz pausada' :
        state.playing ? 'Reproduzindo voz' : state.queued ? 'Voz aguardando a próxima etapa' : '';
    element.hidden = !label;
    element.querySelector('progress').hidden = !state.generating;
    const text = element.querySelector('span');
    if (text.textContent !== label) text.textContent = label;
  }

  window.ChatMetrics = {tokens, voice};
})();
